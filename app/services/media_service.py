import asyncio
import hashlib
import re
import uuid
from typing import Any

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.constants import (
    ALLOWED_AUDIO_MIME_TYPES,
    ALLOWED_DOCUMENT_MIME_TYPES,
    ALLOWED_IMAGE_MIME_TYPES,
    ALLOWED_VIDEO_MIME_TYPES,
    IG_IMAGE_MAX_BYTES,
    IG_MAX_ASPECT_RATIO,
    IG_MIN_ASPECT_RATIO,
    IG_REEL_MAX_DURATION_SECONDS,
    IG_REEL_MIN_DURATION_SECONDS,
    IG_STORY_MAX_DURATION_SECONDS,
    ErrorCode,
)
from app.core.database import Collections, to_object_id
from app.core.exceptions import ConflictException, QuotaExceededException, ValidationException
from app.core.logging import get_logger
from app.core.permissions import assert_resource_owner
from app.enums.media import MediaStatus, MediaType
from app.enums.post import ScheduledPostStatus
from app.repositories.media_repository import MediaFolderRepository, MediaRepository
from app.repositories.misc_repository import ActivityLogRepository
from app.repositories.publishing_repository import PublishJobRepository
from app.schemas.media import (
    CompleteUploadRequest,
    CreateMediaFolderRequest,
    ExtractVideoFrameRequest,
    MediaFolderOut,
    MediaMetadataOut,
    MediaOut,
    MediaProcessingJobOut,
    PresignedUploadOut,
    RequestUploadUrlRequest,
    TransformMediaRequest,
)
from app.services.media_processing import (
    extract_video_frame_jpeg_sync,
    inspect_video_metadata_sync,
    process_image_transform_sync,
    process_initial_image_bytes,
    resolve_ffmpeg_executable,
)
from app.services.storage_service import R2StorageService
from app.utils.pagination import build_page_meta
from app.utils.time import utc_now
from app.utils.validators import sanitize_filename

logger = get_logger(__name__)

_MP4_BRANDS = frozenset(
    {b"isom", b"iso2", b"iso3", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"hvc1", b"M4V ", b"dash", b"msnv"}
)
_DEV_MEDIA_TASKS: set[asyncio.Task[None]] = set()


def _on_dev_media_task_done(task: asyncio.Task[None]) -> None:
    _DEV_MEDIA_TASKS.discard(task)
    if not task.cancelled():
        exc = task.exception()
        if exc is not None:
            logger.error("dev_media_thread_crashed", error=str(exc)[:300])


def _schedule_dev_media_thread(job_id_str: str) -> None:
    """Execute video transform outside FastAPI's event loop when dev Celery worker is offline."""
    from app.workers.media_tasks import execute_media_transform_job

    task = asyncio.create_task(asyncio.to_thread(execute_media_transform_job.run, job_id_str))
    _DEV_MEDIA_TASKS.add(task)
    task.add_done_callback(_on_dev_media_task_done)


def detect_media_signature(
    header: bytes, expected_type: MediaType, declared_mime: str | None = None
) -> str | None:
    """Validate real binary file signatures (magic bytes) rather than trusting MIME/filenames."""
    if expected_type == MediaType.IMAGE:
        if header.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if header.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if header.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
            return "image/webp"
        return None

    if expected_type == MediaType.DOCUMENT:
        if header.startswith(b"%PDF-"):
            return "application/pdf"
        if header.startswith(b"PK\x03\x04"):
            if declared_mime in (
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            ):
                return declared_mime
            return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        if header.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
            if declared_mime in ("application/msword", "application/vnd.ms-powerpoint"):
                return declared_mime
            return "application/msword"
        if declared_mime == "text/plain" and header and b"\x00" not in header:
            try:
                header.decode("utf-8")
                return "text/plain"
            except UnicodeDecodeError:
                return None
        return None

    if expected_type == MediaType.AUDIO:
        if header.startswith(b"OggS"):
            return "audio/ogg"
        if header.startswith(b"#!AMR"):
            return "audio/amr"
        if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE":
            return "audio/wav"
        if header.startswith(b"ID3") or (len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0):
            return "audio/aac" if declared_mime == "audio/aac" else "audio/mpeg"
        if len(header) >= 12 and header[4:8] == b"ftyp":
            return "audio/mp4"
        return None

    # Video formats: MP4 / QuickTime (ISO Base Media File Format: 'ftyp' at offset 4) or WebM/EBML
    if len(header) >= 12 and header[4:8] == b"ftyp":
        brand = header[8:12]
        if brand == b"qt  ":
            return "video/quicktime"
        if brand in _MP4_BRANDS:
            return "video/mp4"
        return None
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    return None


class MediaService:
    """Handles presigned R2 uploads, magic-byte validation, media library, and folders."""

    def __init__(
        self,
        db: AsyncDatabase,
        settings: Settings | None = None,
        storage: R2StorageService | None = None,
    ) -> None:
        self.db = db
        self.settings = settings or get_settings()
        self.storage = storage or R2StorageService(self.settings)
        self.media_repo = MediaRepository(db)
        self.folder_repo = MediaFolderRepository(db)
        self.publish_jobs = PublishJobRepository(db)
        self.activity_logs = ActivityLogRepository(db)

    def _to_media_out(
        self,
        doc: dict[str, Any],
        *,
        include_thumbnail_url: bool = False,
        include_download_url: bool = False,
    ) -> MediaOut:
        thumb_url = None
        download_url = None
        if self.storage.is_configured():
            if include_thumbnail_url and doc.get("thumbnail_key"):
                thumb_url = self.storage.create_presigned_get_url_sync(
                    object_key=doc["thumbnail_key"], expires_in=900
                )
            if include_download_url and doc.get("object_key") and doc.get("status") == MediaStatus.READY:
                download_url = self.storage.create_presigned_get_url_sync(
                    object_key=doc["object_key"], expires_in=900
                )
        ffprobe = (doc.get("metadata") or {}).get("ffprobe") or {}
        width = doc.get("width") or ffprobe.get("width")
        height = doc.get("height") or ffprobe.get("height")
        aspect = ffprobe.get("aspect_ratio")
        if aspect is None and isinstance(width, int) and isinstance(height, int) and height > 0:
            aspect = round(width / height, 4)
        return MediaOut(
            id=str(doc["_id"]),
            filename=doc["filename"],
            media_type=MediaType(doc["media_type"]),
            mime_type=doc["mime_type"],
            file_size_bytes=int(doc["file_size_bytes"]),
            processed_size_bytes=doc.get("processed_size_bytes"),
            status=MediaStatus(doc["status"]),
            width=width,
            height=height,
            aspect_ratio=aspect,
            duration_seconds=doc.get("duration_seconds") or ffprobe.get("duration_seconds"),
            frame_rate=ffprobe.get("frame_rate"),
            container_format=ffprobe.get("container_format"),
            video_codec=ffprobe.get("video_codec"),
            audio_codec=ffprobe.get("audio_codec"),
            has_audio=ffprobe.get("has_audio"),
            bit_rate=ffprobe.get("bit_rate"),
            is_original=doc.get("purpose") not in ("edited_variant", "reel_cover"),
            variant_kind=(
                str(doc.get("purpose"))
                if doc.get("purpose") in ("edited_variant", "reel_cover")
                else ("platform_jpeg_derivative" if doc.get("processed_key") else "original")
            ),
            source_media_id=str(doc["source_media_id"]) if doc.get("source_media_id") else None,
            purpose=doc.get("purpose"),
            target_platform=doc.get("target_platform"),
            target_account_id=(
                str(doc["target_account_id"]) if doc.get("target_account_id") else None
            ),
            content_type=doc.get("content_type"),
            transform_spec=doc.get("transform_spec"),
            folder_id=str(doc["folder_id"]) if doc.get("folder_id") else None,
            thumbnail_url=thumb_url,
            download_url=download_url,
            validation_error=doc.get("validation_error"),
            created_at=doc["created_at"],
            updated_at=doc["updated_at"],
        )

    async def create_folder(
        self, user_id: ObjectId, payload: CreateMediaFolderRequest
    ) -> MediaFolderOut:
        cleaned = payload.name.strip()
        norm = cleaned.lower()
        existing = await self.folder_repo.col.find_one(
            {"user_id": user_id, "name_normalized": norm}
        )
        if existing is not None:
            raise ConflictException(message="A media folder with this name already exists.")
        doc = await self.folder_repo.insert_one(
            {"user_id": user_id, "name": cleaned, "name_normalized": norm}
        )
        return MediaFolderOut(id=str(doc["_id"]), name=doc["name"], created_at=doc["created_at"])

    async def list_folders(self, user_id: ObjectId) -> list[MediaFolderOut]:
        docs = await self.folder_repo.list_for_user(user_id)
        return [
            MediaFolderOut(id=str(d["_id"]), name=d["name"], created_at=d["created_at"])
            for d in docs
        ]

    async def _validate_upload_preconditions(
        self,
        *,
        user_id: ObjectId,
        filename: str,
        content_type: str,
        file_size_bytes: int,
        media_type: MediaType,
        folder_id: str | None,
    ) -> tuple[str, str, ObjectId | None, str]:
        self.storage.ensure_configured()
        normalized_ct = content_type.lower().strip()

        if media_type == MediaType.IMAGE:
            if normalized_ct not in ALLOWED_IMAGE_MIME_TYPES:
                raise ValidationException(
                    message=f"Unsupported image MIME type: {normalized_ct}",
                    details={"allowed": list(ALLOWED_IMAGE_MIME_TYPES.keys())},
                )
            max_bytes = self.settings.MAX_IMAGE_SIZE_MB * 1024 * 1024
            ext = ALLOWED_IMAGE_MIME_TYPES[normalized_ct]
        elif media_type == MediaType.DOCUMENT:
            if normalized_ct not in ALLOWED_DOCUMENT_MIME_TYPES:
                raise ValidationException(
                    message=f"Unsupported document MIME type: {normalized_ct}",
                    details={"allowed": list(ALLOWED_DOCUMENT_MIME_TYPES.keys())},
                )
            max_bytes = self.settings.MAX_DOCUMENT_SIZE_MB * 1024 * 1024
            ext = ALLOWED_DOCUMENT_MIME_TYPES[normalized_ct]
        elif media_type == MediaType.AUDIO:
            if normalized_ct not in ALLOWED_AUDIO_MIME_TYPES:
                raise ValidationException(
                    message=f"Unsupported audio MIME type: {normalized_ct}",
                    details={"allowed": list(ALLOWED_AUDIO_MIME_TYPES.keys())},
                )
            max_bytes = self.settings.MAX_AUDIO_SIZE_MB * 1024 * 1024
            ext = ALLOWED_AUDIO_MIME_TYPES[normalized_ct]
        else:
            if normalized_ct not in ALLOWED_VIDEO_MIME_TYPES:
                raise ValidationException(
                    message=f"Unsupported video MIME type: {normalized_ct}",
                    details={"allowed": list(ALLOWED_VIDEO_MIME_TYPES.keys())},
                )
            max_bytes = self.settings.MAX_VIDEO_SIZE_MB * 1024 * 1024
            ext = ALLOWED_VIDEO_MIME_TYPES[normalized_ct]

        if file_size_bytes <= 0 or file_size_bytes > max_bytes:
            raise ValidationException(
                message=f"File exceeds maximum allowed size ({max_bytes // (1024 * 1024)} MB)."
            )

        used_bytes = await self.media_repo.get_user_storage_bytes(user_id)
        quota_bytes = self.settings.MAX_USER_STORAGE_MB * 1024 * 1024
        if used_bytes + file_size_bytes > quota_bytes:
            raise QuotaExceededException(
                message="User storage quota exceeded.",
                details={"used_bytes": used_bytes, "quota_bytes": quota_bytes},
            )

        folder_oid: ObjectId | None = None
        if folder_id:
            folder_doc = await self.folder_repo.find_owned_by_id(folder_id, user_id)
            checked_folder = assert_resource_owner(
                folder_doc, user_id, not_found_message="Media folder not found."
            )
            folder_oid = checked_folder["_id"]

        safe_name = sanitize_filename(filename, fallback=f"media{ext}")
        object_key = f"users/{user_id}/media/{uuid.uuid4().hex}{ext}"
        return normalized_ct, safe_name, folder_oid, object_key

    async def initiate_upload(
        self, user_id: ObjectId, payload: RequestUploadUrlRequest
    ) -> PresignedUploadOut:
        content_type, safe_name, folder_oid, object_key = await self._validate_upload_preconditions(
            user_id=user_id,
            filename=payload.filename,
            content_type=payload.content_type,
            file_size_bytes=payload.file_size_bytes,
            media_type=payload.media_type,
            folder_id=payload.folder_id,
        )

        multipart_upload_id: str | None = None
        upload_url: str | None = None
        part_urls: list[dict[str, Any]] = []

        if payload.multipart or payload.file_size_bytes > 50 * 1024 * 1024:
            multipart_upload_id = await self.storage.create_multipart_upload(
                object_key=object_key, content_type=content_type
            )
            part_urls = await self.storage.create_presigned_part_urls(
                object_key=object_key,
                upload_id=multipart_upload_id,
                part_count=max(1, payload.part_count),
            )
            upload_mode = "multipart"
        else:
            upload_url = await self.storage.create_presigned_put_url(
                object_key=object_key, content_type=content_type
            )
            upload_mode = "single_put"

        media_doc = await self.media_repo.insert_one(
            {
                "user_id": user_id,
                "folder_id": folder_oid,
                "filename": safe_name,
                "object_key": object_key,
                "thumbnail_key": None,
                "processed_key": None,
                "media_type": payload.media_type,
                "mime_type": content_type,
                "file_size_bytes": payload.file_size_bytes,
                "status": MediaStatus.PENDING_UPLOAD,
                "multipart_upload_id": multipart_upload_id,
                "width": None,
                "height": None,
                "duration_seconds": None,
                "validation_error": None,
                "metadata": {},
            }
        )

        return PresignedUploadOut(
            media_id=str(media_doc["_id"]),
            object_key=object_key,
            upload_mode=upload_mode,
            upload_url=upload_url,
            multipart_upload_id=multipart_upload_id,
            part_urls=part_urls,
            expires_in_seconds=self.settings.R2_PRESIGN_UPLOAD_EXPIRE_SECONDS,
            required_headers={"Content-Type": content_type} if upload_mode == "single_put" else {},
        )

    async def complete_upload(self, user_id: ObjectId, payload: CompleteUploadRequest) -> MediaOut:
        self.storage.ensure_configured()
        media_doc = await self.media_repo.find_owned_by_id(payload.media_id, user_id)
        checked = assert_resource_owner(
            media_doc, user_id, not_found_message="Media item not found."
        )

        if checked["status"] == MediaStatus.READY:
            return self._to_media_out(checked, include_thumbnail_url=True, include_download_url=True)

        if checked.get("multipart_upload_id"):
            upload_id = payload.upload_id or checked["multipart_upload_id"]
            if not payload.parts:
                raise ValidationException(message="Multipart upload parts list is required.")
            await self.storage.complete_multipart_upload(
                object_key=checked["object_key"],
                upload_id=upload_id,
                parts=[p.model_dump() for p in payload.parts],
            )

        await self.media_repo.update_owned_by_id(
            checked["_id"], user_id, {"status": MediaStatus.QUARANTINED}
        )

        head = await self.storage.head_object(checked["object_key"])
        actual_size = int(head.get("ContentLength", 0))
        media_type = MediaType(checked["media_type"])
        max_bytes = (
            (
                self.settings.MAX_IMAGE_SIZE_MB
                if media_type == MediaType.IMAGE
                else (
                    self.settings.MAX_DOCUMENT_SIZE_MB
                    if media_type == MediaType.DOCUMENT
                    else (
                        self.settings.MAX_AUDIO_SIZE_MB
                        if media_type == MediaType.AUDIO
                        else self.settings.MAX_VIDEO_SIZE_MB
                    )
                )
            )
            * 1024
            * 1024
        )

        if actual_size <= 0 or actual_size > max_bytes:
            await self._fail_quarantined_media(
                checked["_id"],
                user_id,
                checked["object_key"],
                "Uploaded file size is invalid or exceeds limit.",
            )
            raise ValidationException(message="Uploaded file size is invalid or exceeds limit.")

        # Re-verify user storage quota against real uploaded byte size (prevents 1-byte presign bypass)
        used_bytes = await self.media_repo.get_user_storage_bytes(user_id)
        reserved_bytes = int(checked.get("file_size_bytes") or 0)
        quota_bytes = self.settings.MAX_USER_STORAGE_MB * 1024 * 1024
        if (used_bytes - reserved_bytes + actual_size) > quota_bytes:
            await self._fail_quarantined_media(
                checked["_id"],
                user_id,
                checked["object_key"],
                "Uploaded file exceeds remaining user storage quota.",
            )
            raise QuotaExceededException(
                message="User storage quota exceeded.",
                details={"used_bytes": used_bytes, "quota_bytes": quota_bytes},
            )

        header_bytes = await self.storage.get_object_bytes(
            checked["object_key"], byte_range="bytes=0-63"
        )
        detected_mime = detect_media_signature(
            header_bytes, media_type, declared_mime=checked.get("mime_type")
        )
        if not detected_mime:
            await self._fail_quarantined_media(
                checked["_id"],
                user_id,
                checked["object_key"],
                "File signature does not match an allowed media format.",
            )
            raise ValidationException(
                message="Uploaded file signature failed security verification."
            )

        updates: dict[str, Any] = {
            "file_size_bytes": actual_size,
            "mime_type": detected_mime,
            "validation_error": None,
        }

        if media_type == MediaType.IMAGE:
            raw_bytes = await self.storage.get_object_bytes(checked["object_key"])
            needs_jpeg = detected_mime in ("image/png", "image/webp", "image/gif")
            try:
                width, height, thumb_bytes, jpeg_bytes = await asyncio.to_thread(
                    process_initial_image_bytes, raw_bytes, generate_jpeg_derivative=needs_jpeg
                )
            except Exception as exc:
                await self._fail_quarantined_media(
                    checked["_id"], user_id, checked["object_key"], f"Invalid image content: {exc}"
                )
                raise ValidationException(message="Image content is corrupted or unsafe.") from exc

            thumb_key = f"users/{user_id}/thumbnails/{checked['_id']}.jpg"
            await self.storage.put_object_bytes(
                object_key=thumb_key, data=thumb_bytes, content_type="image/jpeg"
            )
            processed_key: str | None = None
            processed_size_bytes: int | None = None
            if jpeg_bytes is not None:
                processed_key = f"users/{user_id}/processed/{checked['_id']}.jpg"
                await self.storage.put_object_bytes(
                    object_key=processed_key, data=jpeg_bytes, content_type="image/jpeg"
                )
                processed_size_bytes = len(jpeg_bytes)
            updates.update(
                {
                    "width": width,
                    "height": height,
                    "thumbnail_key": thumb_key,
                    "processed_key": processed_key,
                    "processed_size_bytes": processed_size_bytes,
                    "checksum_sha256": hashlib.sha256(raw_bytes).hexdigest(),
                    "status": MediaStatus.READY,
                }
            )
        elif media_type in (MediaType.DOCUMENT, MediaType.AUDIO):
            updates.update(
                {
                    "status": MediaStatus.READY,
                }
            )
        else:
            presigned_get = await self.storage.create_presigned_get_url(
                object_key=checked["object_key"], expires_in=300
            )
            probe_info = await asyncio.to_thread(
                inspect_video_metadata_sync, self.settings, presigned_get
            )
            vid_duration = probe_info.get("duration_seconds")
            poster_ts = min(0.5, float(vid_duration) * 0.1) if vid_duration else 0.0
            vid_thumb_bytes: bytes | None = await asyncio.to_thread(
                extract_video_frame_jpeg_sync,
                self.settings,
                presigned_get,
                timestamp_seconds=poster_ts,
                max_width=640,
            )
            vid_thumb_key: str | None = None
            if vid_thumb_bytes:
                vid_thumb_key = f"users/{user_id}/thumbnails/{checked['_id']}.jpg"
                await self.storage.put_object_bytes(
                    object_key=vid_thumb_key, data=vid_thumb_bytes, content_type="image/jpeg"
                )
            updates.update(
                {
                    "width": probe_info.get("width"),
                    "height": probe_info.get("height"),
                    "duration_seconds": vid_duration,
                    "thumbnail_key": vid_thumb_key,
                    "metadata": {"ffprobe": probe_info},
                    "status": MediaStatus.READY,
                }
            )

        updated = await self.media_repo.update_owned_by_id(checked["_id"], user_id, updates)
        assert updated is not None
        await self.activity_logs.record(
            user_id=user_id,
            action="media.upload_completed",
            resource_type="media",
            resource_id=str(updated["_id"]),
        )
        return self._to_media_out(updated, include_thumbnail_url=True, include_download_url=True)

    async def upload_direct(
        self,
        user_id: ObjectId,
        *,
        filename: str,
        content_type: str,
        media_type: MediaType,
        data: bytes,
        folder_id: str | None = None,
    ) -> MediaOut:
        """Validate magic bytes and content synchronously in thread pool, upload to R2, and register READY."""
        _, safe_name, folder_oid, object_key = await self._validate_upload_preconditions(
            user_id=user_id,
            filename=filename,
            content_type=content_type,
            file_size_bytes=len(data),
            media_type=media_type,
            folder_id=folder_id,
        )
        detected_mime = detect_media_signature(
            data[:64], media_type, declared_mime=content_type.lower().strip()
        )
        if not detected_mime:
            raise ValidationException(
                message="Uploaded file signature failed security verification."
            )

        media_id = ObjectId()
        width: int | None = None
        height: int | None = None
        duration_seconds: float | None = None
        thumbnail_key: str | None = None
        processed_key: str | None = None
        processed_size_bytes: int | None = None
        metadata: dict[str, Any] = {}

        if media_type == MediaType.IMAGE:
            needs_jpeg = detected_mime in ("image/png", "image/webp", "image/gif")
            try:
                width, height, thumb_bytes, jpeg_bytes = await asyncio.to_thread(
                    process_initial_image_bytes, data, generate_jpeg_derivative=needs_jpeg
                )
            except Exception as exc:
                raise ValidationException(
                    message="Image content is corrupted or unsafe."
                ) from exc
            thumbnail_key = f"users/{user_id}/thumbnails/{media_id}.jpg"
            await self.storage.put_object_bytes(
                object_key=object_key, data=data, content_type=detected_mime
            )
            await self.storage.put_object_bytes(
                object_key=thumbnail_key, data=thumb_bytes, content_type="image/jpeg"
            )
            if jpeg_bytes is not None:
                processed_key = f"users/{user_id}/processed/{media_id}.jpg"
                await self.storage.put_object_bytes(
                    object_key=processed_key, data=jpeg_bytes, content_type="image/jpeg"
                )
                processed_size_bytes = len(jpeg_bytes)
        elif media_type in (MediaType.DOCUMENT, MediaType.AUDIO):
            await self.storage.put_object_bytes(
                object_key=object_key, data=data, content_type=detected_mime
            )
        else:
            await self.storage.put_object_bytes(
                object_key=object_key, data=data, content_type=detected_mime
            )
            presigned_get = await self.storage.create_presigned_get_url(
                object_key=object_key, expires_in=300
            )
            probe_info = await asyncio.to_thread(
                inspect_video_metadata_sync, self.settings, presigned_get
            )
            width = probe_info.get("width")
            height = probe_info.get("height")
            duration_seconds = probe_info.get("duration_seconds")
            metadata = {"ffprobe": probe_info}
            poster_ts = min(0.5, float(duration_seconds) * 0.1) if duration_seconds else 0.0
            vid_thumb_bytes: bytes | None = await asyncio.to_thread(
                extract_video_frame_jpeg_sync,
                self.settings,
                presigned_get,
                timestamp_seconds=poster_ts,
                max_width=640,
            )
            if vid_thumb_bytes:
                thumbnail_key = f"users/{user_id}/thumbnails/{media_id}.jpg"
                await self.storage.put_object_bytes(
                    object_key=thumbnail_key, data=vid_thumb_bytes, content_type="image/jpeg"
                )

        media_doc = await self.media_repo.insert_one(
            {
                "_id": media_id,
                "user_id": user_id,
                "folder_id": folder_oid,
                "filename": safe_name,
                "object_key": object_key,
                "thumbnail_key": thumbnail_key,
                "processed_key": processed_key,
                "processed_size_bytes": processed_size_bytes,
                "media_type": media_type,
                "mime_type": detected_mime,
                "file_size_bytes": len(data),
                "checksum_sha256": hashlib.sha256(data).hexdigest(),
                "status": MediaStatus.READY,
                "multipart_upload_id": None,
                "width": width,
                "height": height,
                "duration_seconds": duration_seconds,
                "validation_error": None,
                "metadata": metadata,
            }
        )
        await self.activity_logs.record(
            user_id=user_id,
            action="media.upload_direct",
            resource_type="media",
            resource_id=str(media_doc["_id"]),
        )
        return self._to_media_out(media_doc, include_thumbnail_url=True, include_download_url=True)

    async def _fail_quarantined_media(
        self, media_id: ObjectId, user_id: ObjectId, object_key: str, reason: str
    ) -> None:
        try:
            await self.storage.delete_object(object_key)
        except Exception as exc:
            logger.warning("quarantine_cleanup_failed", key=object_key, error=str(exc))
        await self.media_repo.update_owned_by_id(
            media_id,
            user_id,
            {"status": MediaStatus.FAILED, "validation_error": reason},
        )

    async def list_media(
        self,
        user_id: ObjectId,
        *,
        page: int = 1,
        page_size: int = 20,
        media_type: MediaType | None = None,
        folder_id: str | None = None,
        search: str | None = None,
        status: MediaStatus | None = None,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {
            "user_id": user_id,
            "status": status.value if status else {"$ne": MediaStatus.DELETED},
        }
        if media_type:
            query["media_type"] = media_type.value
        if folder_id:
            query["folder_id"] = to_object_id(folder_id, field_name="folder_id")
        if search and search.strip():
            # Escape regex metacharacters to prevent ReDoS / regex injection
            escaped = re.escape(search.strip()[:80])
            query["filename"] = {"$regex": escaped, "$options": "i"}

        docs, total = await self.media_repo.list_paginated(query, page=page, page_size=page_size)
        items = [
            self._to_media_out(
                doc, include_thumbnail_url=True, include_download_url=True
            ).model_dump(mode="json")
            for doc in docs
        ]
        return {
            "items": items,
            "pagination": build_page_meta(page=page, page_size=page_size, total=total).model_dump(),
        }

    async def get_media(self, user_id: ObjectId, media_id: str) -> MediaOut:
        doc = await self.media_repo.find_owned_by_id(media_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Media item not found.")
        if checked.get("status") == MediaStatus.DELETED:
            assert_resource_owner(None, user_id, not_found_message="Media item not found.")
        return self._to_media_out(checked, include_thumbnail_url=True, include_download_url=True)

    async def get_download_url(self, user_id: ObjectId, media_id: str) -> dict[str, Any]:
        self.storage.ensure_configured()
        doc = await self.media_repo.find_owned_by_id(media_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Media item not found.")
        if checked.get("status") != MediaStatus.READY:
            raise ValidationException(
                message="Media is not ready for download.",
                code=ErrorCode.MEDIA_NOT_READY,
            )
        url = await self.storage.create_presigned_get_url(object_key=checked["object_key"])
        return {
            "media_id": str(checked["_id"]),
            "download_url": url,
            "expires_in_seconds": self.settings.R2_PRESIGN_DOWNLOAD_EXPIRE_SECONDS,
        }

    async def delete_media(self, user_id: ObjectId, media_id: str) -> None:
        doc = await self.media_repo.find_owned_by_id(media_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Media item not found.")

        if await self.publish_jobs.has_active_jobs_for_media(user_id, checked["_id"]):
            raise ConflictException(
                message="Cannot delete media currently required by active publishing jobs.",
                code=ErrorCode.MEDIA_IN_USE,
            )

        scheduled_ref = await self.db[Collections.SCHEDULED_POSTS].find_one(
            {
                "user_id": user_id,
                "status": {"$in": [ScheduledPostStatus.SCHEDULED, ScheduledPostStatus.CLAIMING]},
                "media_ids": checked["_id"],
            },
            {"_id": 1},
        )
        if scheduled_ref is not None:
            raise ConflictException(
                message="Cannot delete media currently attached to a pending scheduled post.",
                code=ErrorCode.MEDIA_IN_USE,
            )

        draft_or_scheduled_post = await self.db[Collections.POSTS].find_one(
            {
                "user_id": user_id,
                "status": {"$in": ["draft", "scheduled", "publishing"]},
                "$or": [{"media_ids": checked["_id"]}, {"cover_media_id": checked["_id"]}],
            },
            {"_id": 1},
        )
        if draft_or_scheduled_post is not None:
            raise ConflictException(
                message="Cannot delete media currently referenced by an active draft or scheduled post.",
                code=ErrorCode.MEDIA_IN_USE,
            )

        variant_ref = await self.db[Collections.POST_VARIANTS].find_one(
            {
                "user_id": user_id,
                "$or": [{"media_ids": checked["_id"]}, {"cover_media_id": checked["_id"]}],
            },
            {"post_id": 1},
        )
        if variant_ref is not None:
            parent_post = await self.db[Collections.POSTS].find_one(
                {
                    "_id": variant_ref["post_id"],
                    "user_id": user_id,
                    "status": {"$in": ["draft", "scheduled", "publishing"]},
                },
                {"_id": 1},
            )
            if parent_post is not None:
                raise ConflictException(
                    message="Cannot delete media currently attached to a platform variant in an active draft.",
                    code=ErrorCode.MEDIA_IN_USE,
                )

        if self.storage.is_configured():
            for key_field in ("object_key", "thumbnail_key", "processed_key"):
                key = checked.get(key_field)
                if key:
                    try:
                        await self.storage.delete_object(key)
                    except Exception as exc:
                        logger.warning("media_delete_r2_failed", key=key, error=str(exc))

        await self.media_repo.update_owned_by_id(
            checked["_id"], user_id, {"status": MediaStatus.DELETED}
        )
        await self.activity_logs.record(
            user_id=user_id,
            action="media.deleted",
            resource_type="media",
            resource_id=str(checked["_id"]),
        )

    def _build_ig_compatibility(self, doc: dict[str, Any]) -> dict[str, Any]:
        mtype = MediaType(doc["media_type"])
        mime = (doc.get("mime_type") or "").lower().strip()
        w = doc.get("width")
        h = doc.get("height")
        dur = doc.get("duration_seconds")
        size = int(doc.get("processed_size_bytes") or doc.get("file_size_bytes") or 0)
        ratio = round(w / h, 4) if isinstance(w, int) and isinstance(h, int) and h > 0 else None

        if mtype == MediaType.IMAGE:
            feed_ok = size <= IG_IMAGE_MAX_BYTES and (
                w is None or w >= 320
            ) and (
                ratio is None or (IG_MIN_ASPECT_RATIO - 0.02 <= ratio <= IG_MAX_ASPECT_RATIO + 0.02)
            )
            return {
                "feed_post": feed_ok,
                "carousel": size <= IG_IMAGE_MAX_BYTES,
                "reel": False,
                "story": size <= IG_IMAGE_MAX_BYTES,
                "recommended_aspect_ratios": ["original", "1:1", "4:5", "16:9", "1.91:1"],
                "needs_crop_for_feed": bool(
                    ratio is not None
                    and (ratio < IG_MIN_ASPECT_RATIO - 0.02 or ratio > IG_MAX_ASPECT_RATIO + 0.02)
                ),
            }

        video_ok = mime in ("video/mp4", "video/quicktime")
        reel_ok = video_ok and (
            dur is None or (IG_REEL_MIN_DURATION_SECONDS <= dur <= IG_REEL_MAX_DURATION_SECONDS)
        )
        story_ok = video_ok and (dur is None or dur <= IG_STORY_MAX_DURATION_SECONDS)
        carousel_ok = video_ok and (dur is None or (3.0 <= dur <= 60.0))
        return {
            "feed_post": False,
            "carousel": carousel_ok,
            "reel": reel_ok,
            "story": story_ok,
            "recommended_aspect_ratios": ["9:16", "4:5", "1:1", "16:9"],
            "needs_trim_for_reel": bool(dur is not None and (dur < 3.0 or dur > 900.0)),
            "needs_trim_for_story": bool(dur is not None and dur > 60.0),
            "needs_transcode": not video_ok,
        }

    def _build_platform_compatibility(self, doc: dict[str, Any]) -> dict[str, Any]:
        mtype = MediaType(doc["media_type"])
        mime = (doc.get("mime_type") or "").lower().strip()
        w = doc.get("width")
        h = doc.get("height")
        dur = doc.get("duration_seconds")
        size = int(doc.get("processed_size_bytes") or doc.get("file_size_bytes") or 0)
        ratio = round(w / h, 4) if isinstance(w, int) and isinstance(h, int) and h > 0 else None
        ig_compat = self._build_ig_compatibility(doc)

        if mtype == MediaType.IMAGE:
            return {
                "instagram": ig_compat,
                "facebook": {
                    "photo": mime in ("image/jpeg", "image/png", "image/webp", "image/gif") and size <= 10 * 1024 * 1024,
                    "story": mime in ("image/jpeg", "image/png", "image/webp") and size <= 10 * 1024 * 1024,
                    "recommended_aspect_ratios": ["original", "1:1", "4:5", "16:9", "9:16"],
                },
                "youtube": {
                    "video": False,
                    "shorts": False,
                    "thumbnail": mime in ("image/jpeg", "image/png") and size <= 2 * 1024 * 1024,
                    "note": "YouTube only accepts video files; images can be used as custom thumbnails.",
                },
                "linkedin": {
                    "image": mime in ("image/jpeg", "image/png", "image/gif") and size <= 10 * 1024 * 1024,
                    "carousel": mime in ("image/jpeg", "image/png") and size <= 10 * 1024 * 1024,
                    "recommended_aspect_ratios": ["original", "1:1", "4:5", "16:9"],
                },
                "x": {
                    "image": mime in ("image/jpeg", "image/png", "image/webp", "image/gif") and size <= 5 * 1024 * 1024,
                    "recommended_aspect_ratios": ["original", "1:1", "16:9", "9:16"],
                },
                "pinterest": {
                    "image_pin": mime in ("image/jpeg", "image/png", "image/webp") and size <= 20 * 1024 * 1024,
                    "recommended_aspect_ratios": ["2:3", "original", "1:1", "9:16"],
                },
            }

        mp4_mov = mime in ("video/mp4", "video/quicktime")
        return {
            "instagram": ig_compat,
            "facebook": {
                "video": mime in ("video/mp4", "video/quicktime", "video/webm"),
                "reel": mp4_mov and (dur is None or 3.0 <= dur <= 90.0),
                "story": mp4_mov and (dur is None or dur <= 60.0),
                "recommended_aspect_ratios": ["original", "16:9", "1:1", "4:5", "9:16"],
            },
            "youtube": {
                "video": mime in ("video/mp4", "video/quicktime", "video/webm"),
                "shorts": mime in ("video/mp4", "video/quicktime", "video/webm")
                and (dur is None or dur <= 180.0)
                and (ratio is None or ratio <= 1.02),
                "recommended_aspect_ratios": ["16:9", "9:16", "1:1"],
            },
            "linkedin": {
                "video": mp4_mov and (dur is None or 3.0 <= dur <= 600.0),
                "recommended_aspect_ratios": ["original", "16:9", "1:1", "4:5", "9:16"],
            },
            "x": {
                "video": mp4_mov and (dur is None or dur <= 140.0),
                "recommended_aspect_ratios": ["original", "16:9", "1:1", "9:16"],
            },
            "pinterest": {
                "video_pin": mp4_mov and (dur is None or 4.0 <= dur <= 900.0),
                "recommended_aspect_ratios": ["2:3", "9:16", "1:1", "16:9", "original"],
            },
        }

    async def get_media_metadata(self, user_id: ObjectId, media_id: str) -> MediaMetadataOut:
        doc = await self.media_repo.find_owned_by_id(media_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Media item not found.")
        if checked.get("status") == MediaStatus.DELETED:
            assert_resource_owner(None, user_id, not_found_message="Media item not found.")

        ffprobe = (checked.get("metadata") or {}).get("ffprobe") or {}
        if checked.get("media_type") == MediaType.VIDEO and not ffprobe.get("parsed") and self.storage.is_configured():
            url = await self.storage.create_presigned_get_url(object_key=checked["object_key"], expires_in=300)
            probe_info = await asyncio.to_thread(inspect_video_metadata_sync, self.settings, url)
            if probe_info.get("parsed"):
                checked = (
                    await self.media_repo.update_owned_by_id(
                        checked["_id"],
                        user_id,
                        {
                            "width": probe_info.get("width"),
                            "height": probe_info.get("height"),
                            "duration_seconds": probe_info.get("duration_seconds"),
                            "metadata": {"ffprobe": probe_info},
                        },
                    )
                    or checked
                )
                ffprobe = probe_info

        w = checked.get("width") or ffprobe.get("width")
        h = checked.get("height") or ffprobe.get("height")
        aspect = ffprobe.get("aspect_ratio")
        if aspect is None and isinstance(w, int) and isinstance(h, int) and h > 0:
            aspect = round(w / h, 4)
        return MediaMetadataOut(
            media_id=str(checked["_id"]),
            media_type=MediaType(checked["media_type"]),
            mime_type=checked["mime_type"],
            file_size_bytes=int(checked["file_size_bytes"]),
            width=w,
            height=h,
            aspect_ratio=aspect,
            duration_seconds=checked.get("duration_seconds") or ffprobe.get("duration_seconds"),
            frame_rate=ffprobe.get("frame_rate"),
            container_format=ffprobe.get("container_format"),
            video_codec=ffprobe.get("video_codec"),
            audio_codec=ffprobe.get("audio_codec"),
            has_audio=ffprobe.get("has_audio"),
            ffmpeg_available=resolve_ffmpeg_executable(self.settings) is not None,
            instagram_compatibility=self._build_ig_compatibility(checked),
            platform_compatibility=self._build_platform_compatibility(checked),
        )

    async def extract_video_frame(
        self, user_id: ObjectId, media_id: str, payload: ExtractVideoFrameRequest
    ) -> MediaOut:
        self.storage.ensure_configured()
        doc = await self.media_repo.find_owned_by_id(media_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Media item not found.")
        if checked.get("status") != MediaStatus.READY:
            raise ValidationException(message="Source video must be ready before extracting frames.")
        if checked.get("media_type") != MediaType.VIDEO:
            raise ValidationException(message="Frame extraction is only supported on video media.")

        dur = checked.get("duration_seconds")
        if isinstance(dur, (int, float)) and payload.timestamp_seconds > dur + 0.2:
            raise ValidationException(
                message=f"Selected cover timestamp ({payload.timestamp_seconds:.1f}s) exceeds video duration ({dur:.1f}s)."
            )

        url = await self.storage.create_presigned_get_url(object_key=checked["object_key"], expires_in=300)
        jpeg_bytes = await asyncio.to_thread(
            extract_video_frame_jpeg_sync,
            self.settings,
            url,
            timestamp_seconds=payload.timestamp_seconds,
            max_width=int(checked.get("width") or 1920),
        )
        if not jpeg_bytes:
            raise ValidationException(
                message="Unable to extract frame from video (verify FFmpeg is installed cleanly)."
            )

        width, height, thumb_bytes, _ = await asyncio.to_thread(
            process_initial_image_bytes, jpeg_bytes, generate_jpeg_derivative=False
        )
        new_id = ObjectId()
        cover_key = f"users/{user_id}/processed/{new_id}.jpg"
        thumb_key = f"users/{user_id}/thumbnails/{new_id}.jpg"
        await self.storage.put_object_bytes(
            object_key=cover_key, data=jpeg_bytes, content_type="image/jpeg"
        )
        await self.storage.put_object_bytes(
            object_key=thumb_key, data=thumb_bytes, content_type="image/jpeg"
        )
        base_stem = re.sub(r"\.[^.]+$", "", checked["filename"])[:80]
        cover_doc = await self.media_repo.insert_one(
            {
                "_id": new_id,
                "user_id": user_id,
                "folder_id": checked.get("folder_id"),
                "filename": f"{base_stem}_cover.jpg",
                "object_key": cover_key,
                "thumbnail_key": thumb_key,
                "processed_key": cover_key,
                "processed_size_bytes": len(jpeg_bytes),
                "source_media_id": checked["_id"],
                "purpose": payload.purpose,
                "media_type": MediaType.IMAGE,
                "mime_type": "image/jpeg",
                "file_size_bytes": len(jpeg_bytes),
                "checksum_sha256": hashlib.sha256(jpeg_bytes).hexdigest(),
                "status": MediaStatus.READY,
                "multipart_upload_id": None,
                "width": width,
                "height": height,
                "duration_seconds": None,
                "validation_error": None,
                "transform_spec": {"timestamp_seconds": payload.timestamp_seconds},
                "metadata": {},
            }
        )
        return self._to_media_out(cover_doc, include_thumbnail_url=True, include_download_url=True)

    async def transform_media(
        self, user_id: ObjectId, media_id: str, payload: TransformMediaRequest
    ) -> MediaProcessingJobOut:
        self.storage.ensure_configured()
        doc = await self.media_repo.find_owned_by_id(media_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Media item not found.")
        if checked.get("status") != MediaStatus.READY:
            raise ValidationException(
                message="Source media must be ready before editing or processing.",
                code=ErrorCode.MEDIA_NOT_READY,
            )

        used_bytes = await self.media_repo.get_user_storage_bytes(user_id)
        quota_bytes = self.settings.MAX_USER_STORAGE_MB * 1024 * 1024
        if used_bytes >= quota_bytes:
            raise QuotaExceededException(
                message="User storage quota exceeded.",
                details={"used_bytes": used_bytes, "quota_bytes": quota_bytes},
            )

        mtype = MediaType(checked["media_type"])
        now = utc_now()
        spec = payload.model_dump(mode="json")
        target_plat = payload.target_platform.value
        target_acct_oid = (
            to_object_id(payload.target_account_id, field_name="target_account_id")
            if payload.target_account_id
            else None
        )
        content_type_val = (payload.content_type or payload.post_format or "post").lower().strip()

        # Deduplicate identical ready media variants instead of creating redundant copies
        existing_variant_doc = await self.media_repo.col.find_one(
            {
                "user_id": user_id,
                "source_media_id": checked["_id"],
                "purpose": "edited_variant",
                "status": MediaStatus.READY,
                "transform_spec": spec,
            }
        )
        if existing_variant_doc is not None:
            reuse_job_doc = {
                "_id": ObjectId(),
                "user_id": user_id,
                "source_media_id": checked["_id"],
                "processed_media_id": existing_variant_doc["_id"],
                "status": "ready",
                "transform_spec": spec,
                "error_message": None,
                "created_at": now,
                "updated_at": now,
            }
            await self.db[Collections.MEDIA_PROCESSING_JOBS].insert_one(reuse_job_doc)
            return MediaProcessingJobOut(
                job_id=str(reuse_job_doc["_id"]),
                status="ready",
                source_media_id=str(checked["_id"]),
                processed_media_id=str(existing_variant_doc["_id"]),
                processed_media=self._to_media_out(
                    existing_variant_doc, include_thumbnail_url=True, include_download_url=True
                ),
                transform_spec=spec,
                created_at=now,
                updated_at=now,
            )

        if mtype == MediaType.IMAGE:
            raw_bytes = await self.storage.get_object_bytes(checked["object_key"])
            preserve_png = checked.get("mime_type") == "image/png" and target_plat != "instagram"
            out_format = "PNG" if preserve_png else "JPEG"
            out_mime = "image/png" if preserve_png else "image/jpeg"
            out_ext = "png" if preserve_png else "jpg"
            max_out_width = 1440 if target_plat == "instagram" else 4096
            try:
                out_w, out_h, out_bytes, thumb_bytes = await asyncio.to_thread(
                    process_image_transform_sync,
                    raw_bytes,
                    aspect_ratio=payload.aspect_ratio,
                    crop_x=payload.crop_x,
                    crop_y=payload.crop_y,
                    crop_width=payload.crop_width,
                    crop_height=payload.crop_height,
                    rotation=payload.rotation,
                    max_width=max_out_width,
                    output_format=out_format,
                )
            except Exception as exc:
                raise ValidationException(message=f"Image processing failed: {exc}") from exc

            new_id = ObjectId()
            out_key = f"users/{user_id}/processed/{new_id}.{out_ext}"
            thumb_key = f"users/{user_id}/thumbnails/{new_id}.jpg"
            await self.storage.put_object_bytes(
                object_key=out_key, data=out_bytes, content_type=out_mime
            )
            await self.storage.put_object_bytes(
                object_key=thumb_key, data=thumb_bytes, content_type="image/jpeg"
            )
            base_stem = re.sub(r"\.[^.]+$", "", checked["filename"])[:80]
            processed_doc = await self.media_repo.insert_one(
                {
                    "_id": new_id,
                    "user_id": user_id,
                    "folder_id": checked.get("folder_id"),
                    "filename": f"{base_stem}_{target_plat}.{out_ext}",
                    "object_key": out_key,
                    "thumbnail_key": thumb_key,
                    "processed_key": out_key,
                    "processed_size_bytes": len(out_bytes),
                    "source_media_id": checked["_id"],
                    "purpose": "edited_variant",
                    "target_platform": target_plat,
                    "target_account_id": target_acct_oid,
                    "content_type": content_type_val,
                    "transform_spec": spec,
                    "media_type": MediaType.IMAGE,
                    "mime_type": out_mime,
                    "file_size_bytes": len(out_bytes),
                    "checksum_sha256": hashlib.sha256(out_bytes).hexdigest(),
                    "status": MediaStatus.READY,
                    "multipart_upload_id": None,
                    "width": out_w,
                    "height": out_h,
                    "duration_seconds": None,
                    "validation_error": None,
                    "metadata": {},
                }
            )
            job_doc = {
                "_id": ObjectId(),
                "user_id": user_id,
                "source_media_id": checked["_id"],
                "processed_media_id": new_id,
                "status": "ready",
                "transform_spec": spec,
                "error_message": None,
                "created_at": now,
                "updated_at": now,
            }
            await self.db[Collections.MEDIA_PROCESSING_JOBS].insert_one(job_doc)
            return MediaProcessingJobOut(
                job_id=str(job_doc["_id"]),
                status="ready",
                source_media_id=str(checked["_id"]),
                processed_media_id=str(new_id),
                processed_media=self._to_media_out(
                    processed_doc, include_thumbnail_url=True, include_download_url=True
                ),
                transform_spec=spec,
                created_at=now,
                updated_at=now,
            )

        # Video processing: validate trim range against real source duration & target format limits
        dur = checked.get("duration_seconds")
        trim_start = payload.trim_start_seconds if payload.trim_start_seconds is not None else 0.0
        trim_end = payload.trim_end_seconds if payload.trim_end_seconds is not None else dur
        if isinstance(dur, (int, float)) and trim_end is not None and trim_end > dur + 0.25:
            raise ValidationException(
                message=f"Selected end time ({trim_end:.1f}s) exceeds original video duration ({dur:.1f}s)."
            )
        if trim_end is not None:
            final_dur = trim_end - trim_start
            if final_dur <= 0:
                raise ValidationException(message="Selected video end time must be greater than start time.")
            if target_plat == "instagram":
                if content_type_val == "reel" and (
                    final_dur < IG_REEL_MIN_DURATION_SECONDS or final_dur > IG_REEL_MAX_DURATION_SECONDS
                ):
                    raise ValidationException(
                        message=f"Instagram Reels must be between {int(IG_REEL_MIN_DURATION_SECONDS)}s and {int(IG_REEL_MAX_DURATION_SECONDS)}s (selected {final_dur:.1f}s)."
                    )
                if content_type_val == "story" and final_dur > IG_STORY_MAX_DURATION_SECONDS:
                    raise ValidationException(
                        message=f"Instagram Stories support up to {int(IG_STORY_MAX_DURATION_SECONDS)}s per clip (selected {final_dur:.1f}s)."
                    )
                if content_type_val in ("post", "carousel") and (final_dur < 3.0 or final_dur > 60.0):
                    raise ValidationException(
                        message=f"Instagram Carousel videos must be between 3s and 60s (selected {final_dur:.1f}s)."
                    )
            elif target_plat == "facebook":
                if content_type_val == "reel" and (final_dur < 3.0 or final_dur > 90.0):
                    raise ValidationException(
                        message=f"Facebook Reels must be between 3s and 90s (selected {final_dur:.1f}s)."
                    )
                if content_type_val == "story" and final_dur > 60.0:
                    raise ValidationException(
                        message=f"Facebook Stories support up to 60s per clip (selected {final_dur:.1f}s)."
                    )
            elif target_plat == "youtube":
                if content_type_val == "shorts" and final_dur > 180.0:
                    raise ValidationException(
                        message=f"YouTube Shorts must be 180s or shorter (selected {final_dur:.1f}s)."
                    )
            elif target_plat == "x":
                if final_dur > 140.0:
                    raise ValidationException(
                        message=f"X standard videos cannot exceed 140s (selected {final_dur:.1f}s)."
                    )
            elif target_plat == "linkedin":
                if final_dur < 3.0 or final_dur > 600.0:
                    raise ValidationException(
                        message=f"LinkedIn videos must be between 3s and 600s (selected {final_dur:.1f}s)."
                    )
            elif target_plat == "pinterest":
                if final_dur < 4.0 or final_dur > 900.0:
                    raise ValidationException(
                        message=f"Pinterest Video Pins must be between 4s and 900s (selected {final_dur:.1f}s)."
                    )

        if not resolve_ffmpeg_executable(self.settings):
            raise ValidationException(message="FFmpeg is not installed or available for video processing.")

        new_id = ObjectId()
        out_key = f"users/{user_id}/processed/{new_id}.mp4"
        base_stem = re.sub(r"\.[^.]+$", "", checked["filename"])[:80]
        await self.media_repo.insert_one(
            {
                "_id": new_id,
                "user_id": user_id,
                "folder_id": checked.get("folder_id"),
                "filename": f"{base_stem}_{target_plat}.mp4",
                "object_key": out_key,
                "thumbnail_key": None,
                "processed_key": None,
                "processed_size_bytes": None,
                "source_media_id": checked["_id"],
                "purpose": "edited_variant",
                "target_platform": target_plat,
                "target_account_id": target_acct_oid,
                "content_type": content_type_val,
                "transform_spec": spec,
                "media_type": MediaType.VIDEO,
                "mime_type": "video/mp4",
                "file_size_bytes": int(checked["file_size_bytes"]),
                "status": MediaStatus.PROCESSING,
                "multipart_upload_id": None,
                "width": checked.get("width"),
                "height": checked.get("height"),
                "duration_seconds": (trim_end - trim_start) if trim_end is not None else dur,
                "validation_error": None,
                "metadata": {},
            }
        )
        job_doc = {
            "_id": ObjectId(),
            "user_id": user_id,
            "source_media_id": checked["_id"],
            "processed_media_id": new_id,
            "status": "pending",
            "transform_spec": spec,
            "error_message": None,
            "created_at": now,
            "updated_at": now,
        }
        await self.db[Collections.MEDIA_PROCESSING_JOBS].insert_one(job_doc)

        from app.workers.celery_app import celery_app
        from app.workers.media_tasks import execute_media_transform_job

        job_id_str = str(job_doc["_id"])
        use_dev_fallback = False
        if self.settings.is_development and not self.settings.CELERY_TASK_ALWAYS_EAGER:
            try:
                use_dev_fallback = not bool(
                    await asyncio.to_thread(lambda: celery_app.control.ping(timeout=0.35))
                )
            except Exception:
                use_dev_fallback = False

        if use_dev_fallback:
            _schedule_dev_media_thread(job_id_str)
        else:
            execute_media_transform_job.delay(job_id_str)

        return MediaProcessingJobOut(
            job_id=job_id_str,
            status="pending",
            source_media_id=str(checked["_id"]),
            processed_media_id=str(new_id),
            processed_media=None,
            transform_spec=spec,
            created_at=now,
            updated_at=now,
        )

    async def get_processing_job(self, user_id: ObjectId, job_id: str) -> MediaProcessingJobOut:
        job_oid = to_object_id(job_id, field_name="job_id")
        doc = await self.db[Collections.MEDIA_PROCESSING_JOBS].find_one(
            {"_id": job_oid, "user_id": user_id}
        )
        checked = assert_resource_owner(
            doc, user_id, not_found_message="Media processing job not found."
        )
        processed_media: MediaOut | None = None
        if checked.get("status") == "ready" and checked.get("processed_media_id"):
            m_doc = await self.media_repo.find_owned_by_id(checked["processed_media_id"], user_id)
            if m_doc and m_doc.get("status") == MediaStatus.READY:
                processed_media = self._to_media_out(
                    m_doc, include_thumbnail_url=True, include_download_url=True
                )
        return MediaProcessingJobOut(
            job_id=str(checked["_id"]),
            status=checked["status"],
            source_media_id=str(checked["source_media_id"]),
            processed_media_id=(
                str(checked["processed_media_id"]) if checked.get("processed_media_id") else None
            ),
            processed_media=processed_media,
            transform_spec=checked.get("transform_spec") or {},
            error_message=checked.get("error_message"),
            created_at=checked["created_at"],
            updated_at=checked["updated_at"],
        )

    async def cancel_processing_job(self, user_id: ObjectId, job_id: str) -> MediaProcessingJobOut:
        job_oid = to_object_id(job_id, field_name="job_id")
        now = utc_now()
        updated = await self.db[Collections.MEDIA_PROCESSING_JOBS].find_one_and_update(
            {"_id": job_oid, "user_id": user_id, "status": {"$in": ["pending", "processing"]}},
            {"$set": {"status": "cancelled", "updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )
        if updated is None:
            return await self.get_processing_job(user_id, job_id)
        if updated.get("processed_media_id"):
            await self.media_repo.update_owned_by_id(
                updated["processed_media_id"], user_id, {"status": MediaStatus.DELETED}
            )
        return await self.get_processing_job(user_id, job_id)
