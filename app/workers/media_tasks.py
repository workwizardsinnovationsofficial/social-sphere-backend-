from datetime import timedelta
from pathlib import Path
from typing import Any

from bson import ObjectId
from pymongo import ReturnDocument

from app.core.config import get_settings
from app.core.database import Collections, get_db_manager, to_object_id
from app.core.logging import get_logger
from app.enums.media import MediaStatus
from app.services.media_processing import process_video_transform_with_callback_sync
from app.services.storage_service import R2StorageService
from app.utils.time import utc_now
from app.workers.celery_app import celery_app

logger = get_logger(__name__)


@celery_app.task(name="app.workers.media_tasks.execute_media_transform_job")
def execute_media_transform_job(job_id: str) -> dict[str, Any]:
    """Process an asynchronous video trim/crop/transcode job on R2 media safely."""
    settings = get_settings()
    db = get_db_manager().get_sync_db()
    storage = R2StorageService(settings)
    job_oid = to_object_id(job_id, field_name="job_id")
    now = utc_now()

    job = db[Collections.MEDIA_PROCESSING_JOBS].find_one_and_update(
        {"_id": job_oid, "status": "pending"},
        {"$set": {"status": "processing", "updated_at": now}},
        return_document=ReturnDocument.AFTER,
    )
    if job is None:
        return {"job_id": job_id, "skipped": True}

    user_id: ObjectId = job["user_id"]
    source_id: ObjectId = job["source_media_id"]
    processed_oid: ObjectId = job["processed_media_id"]
    spec: dict[str, Any] = job.get("transform_spec") or {}

    source_doc = db[Collections.MEDIA].find_one(
        {"_id": source_id, "user_id": user_id, "status": MediaStatus.READY}
    )
    if source_doc is None:
        db[Collections.MEDIA_PROCESSING_JOBS].update_one(
            {"_id": job_oid},
            {"$set": {"status": "failed", "error_message": "Source media not available.", "updated_at": utc_now()}},
        )
        db[Collections.MEDIA].update_one(
            {"_id": processed_oid, "user_id": user_id},
            {"$set": {"status": MediaStatus.FAILED, "validation_error": "Source media missing.", "updated_at": utc_now()}},
        )
        return {"job_id": job_id, "status": "failed"}

    processed_key = f"users/{user_id}/processed/{processed_oid}.mp4"
    thumb_key = f"users/{user_id}/thumbnails/{processed_oid}.jpg"
    src_meta = (source_doc.get("metadata") or {}).get("ffprobe") or {}

    try:
        storage.ensure_configured()
        input_url = storage.create_presigned_get_url_sync(
            object_key=source_doc["object_key"], expires_in=900
        )

        def _upload_output(
            out_path: Path, out_size: int, out_meta: dict[str, Any], thumb_bytes: bytes | None
        ) -> dict[str, Any]:
            # Check cancellation right before committing objects to R2
            cur_job = db[Collections.MEDIA_PROCESSING_JOBS].find_one({"_id": job_oid}, {"status": 1})
            if cur_job and cur_job.get("status") == "cancelled":
                return {"cancelled": True}

            storage.upload_file_sync(
                file_path=str(out_path), object_key=processed_key, content_type="video/mp4"
            )
            uploaded_thumb: str | None = None
            if thumb_bytes:
                storage.put_object_bytes_sync(
                    object_key=thumb_key, data=thumb_bytes, content_type="image/jpeg"
                )
                uploaded_thumb = thumb_key
            return {"uploaded_thumb": uploaded_thumb}

        result = process_video_transform_with_callback_sync(
            settings,
            input_url=input_url,
            source_width=source_doc.get("width"),
            source_height=source_doc.get("height"),
            source_duration=source_doc.get("duration_seconds"),
            has_audio=bool(src_meta.get("has_audio", True)),
            aspect_ratio=str(spec.get("aspect_ratio") or "original"),
            crop_x=float(spec.get("crop_x", 0.0)),
            crop_y=float(spec.get("crop_y", 0.0)),
            crop_width=float(spec.get("crop_width", 1.0)),
            crop_height=float(spec.get("crop_height", 1.0)),
            trim_start=spec.get("trim_start_seconds"),
            trim_end=spec.get("trim_end_seconds"),
            rotation=int(spec.get("rotation") or 0),
            preserve_audio=bool(spec.get("preserve_audio", True)),
            max_width=(
                3840
                if spec.get("target_platform") == "youtube"
                else (1080 if spec.get("target_platform") == "instagram" else 1920)
            ),
            source_ffprobe=src_meta,
            on_output_file=_upload_output,
        )

        if result.get("cancelled"):
            db[Collections.MEDIA].update_one(
                {"_id": processed_oid, "user_id": user_id},
                {"$set": {"status": MediaStatus.DELETED, "updated_at": utc_now()}},
            )
            return {"job_id": job_id, "status": "cancelled"}

        out_meta = result.get("metadata") or {}
        finished_at = utc_now()
        # Atomic ready commit unless user cancelled concurrently
        committed = db[Collections.MEDIA_PROCESSING_JOBS].find_one_and_update(
            {"_id": job_oid, "status": "processing"},
            {"$set": {"status": "ready", "error_message": None, "updated_at": finished_at}},
            return_document=ReturnDocument.AFTER,
        )
        if committed is None:
            for key in (processed_key, result.get("uploaded_thumb")):
                if key:
                    try:
                        storage.delete_object_sync(key)
                    except Exception as exc:
                        logger.warning("media_cancel_r2_cleanup_failed", key=key, error=str(exc))
            db[Collections.MEDIA].update_one(
                {"_id": processed_oid, "user_id": user_id},
                {"$set": {"status": MediaStatus.DELETED, "updated_at": finished_at}},
            )
            return {"job_id": job_id, "status": "cancelled"}

        db[Collections.MEDIA].update_one(
            {"_id": processed_oid, "user_id": user_id},
            {
                "$set": {
                    "object_key": processed_key,
                    "thumbnail_key": result.get("uploaded_thumb"),
                    "mime_type": "video/mp4",
                    "file_size_bytes": int(result["file_size_bytes"]),
                    "width": out_meta.get("width") or source_doc.get("width"),
                    "height": out_meta.get("height") or source_doc.get("height"),
                    "duration_seconds": out_meta.get("duration_seconds")
                    or source_doc.get("duration_seconds"),
                    "status": MediaStatus.READY,
                    "validation_error": None,
                    "metadata": {"ffprobe": out_meta},
                    "updated_at": finished_at,
                }
            },
        )
        return {"job_id": job_id, "status": "ready", "processed_media_id": str(processed_oid)}
    except Exception as exc:
        err_msg = str(exc)[:300]
        logger.warning("media_transform_job_failed", job_id=job_id, error=err_msg)
        failed_at = utc_now()
        db[Collections.MEDIA_PROCESSING_JOBS].update_one(
            {"_id": job_oid, "status": {"$ne": "cancelled"}},
            {"$set": {"status": "failed", "error_message": err_msg, "updated_at": failed_at}},
        )
        db[Collections.MEDIA].update_one(
            {"_id": processed_oid, "user_id": user_id},
            {"$set": {"status": MediaStatus.FAILED, "validation_error": err_msg, "updated_at": failed_at}},
        )
        return {"job_id": job_id, "status": "failed", "error": err_msg}


@celery_app.task(name="app.workers.media_tasks.cleanup_orphaned_media")
def cleanup_orphaned_media() -> dict[str, Any]:
    """Periodic Celery Beat task deleting stale uncompleted or failed uploads older than 24h."""
    settings = get_settings()
    db = get_db_manager().get_sync_db()
    storage = R2StorageService(settings)
    cutoff = utc_now() - timedelta(hours=24)

    orphans = list(
        db[Collections.MEDIA]
        .find(
            {
                "status": {
                    "$in": [MediaStatus.PENDING_UPLOAD, MediaStatus.QUARANTINED, MediaStatus.FAILED]
                },
                "created_at": {"$lt": cutoff},
            }
        )
        .limit(200)
    )

    cleaned = 0
    for doc in orphans:
        if storage.is_configured():
            for key_field in ("object_key", "thumbnail_key", "processed_key"):
                key = doc.get(key_field)
                if key:
                    try:
                        storage.delete_object_sync(key)
                    except Exception as exc:
                        logger.warning("orphan_r2_delete_failed", key=key, error=str(exc))
        db[Collections.MEDIA].update_one(
            {"_id": doc["_id"]},
            {"$set": {"status": MediaStatus.DELETED, "updated_at": utc_now()}},
        )
        cleaned += 1

    if cleaned:
        logger.info("orphaned_media_cleaned", count=cleaned)
    return {"cleaned": cleaned}
