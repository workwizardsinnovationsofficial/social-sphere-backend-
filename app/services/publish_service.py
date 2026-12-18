import asyncio
import time
import uuid
from datetime import datetime
from typing import Any

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.database import Database

from app.core.config import Settings, get_settings
from app.core.constants import ErrorCode
from app.core.database import Collections
from app.core.exceptions import (
    ConflictException,
    ValidationException,
    VersionConflictException,
)
from app.core.logging import get_logger
from app.core.permissions import assert_resource_owner
from app.core.redis import RedisManager
from app.enums.post import OutboxStatus, PostStatus, PublishJobStatus
from app.enums.social import ConnectionStatus, SocialPlatform
from app.repositories.media_repository import MediaRepository
from app.repositories.misc_repository import ActivityLogRepository
from app.repositories.post_repository import PostRepository, PostVariantRepository
from app.repositories.publishing_repository import (
    JobOutboxRepository,
    PublishAttemptRepository,
    PublishJobRepository,
    ScheduledPostRepository,
)
from app.repositories.social_repository import SocialAccountRepository
from app.schemas.publishing import (
    PublishConfirmRequest,
    PublishJobOut,
    PublishStatusResponse,
    RetryPublishRequest,
)
from app.services.preview_service import PreviewService
from app.utils.time import utc_now

logger = get_logger(__name__)

_ACTIVE_JOB_STATUSES = frozenset(
    {
        PublishJobStatus.PENDING.value,
        PublishJobStatus.QUEUED.value,
        PublishJobStatus.PROCESSING.value,
        PublishJobStatus.UPLOADING_MEDIA.value,
        PublishJobStatus.PUBLISHING.value,
        PublishJobStatus.RETRYING.value,
    }
)
_DEV_PUBLISH_TASKS: set[asyncio.Task[None]] = set()


def _execute_publish_job_in_dev_thread(job_id_str: str) -> None:
    """Execute a publish job (and bounded verification polling) in local dev when Celery worker is offline."""
    from app.workers.publish_tasks import execute_publish_job, verify_publish_job_status

    for _ in range(5):
        res = execute_publish_job.run(job_id_str)
        if not isinstance(res, dict):
            return
        if res.get("status") == "retrying":
            delay = min(max(int(res.get("retry_after") or 2), 1), 65)
            time.sleep(delay)
            continue
        if res.get("status") == "processing":
            for _poll in range(18):
                delay = min(max(int(res.get("verify_after") or 5), 2), 60)
                time.sleep(delay)
                res = verify_publish_job_status.run(job_id_str)
                if not isinstance(res, dict) or res.get("status") != "processing":
                    return
        return


def _on_dev_task_done(task: asyncio.Task[None]) -> None:
    _DEV_PUBLISH_TASKS.discard(task)
    if not task.cancelled():
        exc = task.exception()
        if exc is not None:
            logger.error("dev_publish_thread_crashed", error=str(exc)[:300])


def _schedule_dev_publish_thread(job_id_str: str) -> None:
    """Run a single publish job on a background worker thread without blocking FastAPI."""
    task = asyncio.create_task(asyncio.to_thread(_execute_publish_job_in_dev_thread, job_id_str))
    _DEV_PUBLISH_TASKS.add(task)
    task.add_done_callback(_on_dev_task_done)


def _job_doc_to_out(doc: dict[str, Any]) -> PublishJobOut:
    snap = doc.get("snapshot") or {}
    return PublishJobOut(
        id=str(doc["_id"]),
        operation_id=doc["operation_id"],
        post_id=str(doc["post_id"]),
        variant_id=str(doc["variant_id"]),
        social_account_id=str(doc["social_account_id"]),
        platform=SocialPlatform(doc["platform"]),
        account_username=doc.get("account_username") or snap.get("username"),
        account_display_name=doc.get("account_display_name") or snap.get("display_name"),
        account_profile_image_url=doc.get("account_profile_image_url"),
        post_format=doc.get("post_format") or snap.get("post_format"),
        content_type=doc.get("content_type") or snap.get("content_type"),
        status=PublishJobStatus(doc["status"]),
        attempt_count=int(doc.get("attempt_count", 0)),
        max_attempts=int(doc.get("max_attempts", 3)),
        creation_id=doc.get("creation_id"),
        external_post_id=doc.get("external_post_id"),
        external_post_url=doc.get("external_post_url"),
        first_comment_status=doc.get("first_comment_status"),
        first_comment_id=doc.get("first_comment_id"),
        first_comment_error=doc.get("first_comment_error"),
        comment_control_status=doc.get("comment_control_status"),
        comment_control_error=doc.get("comment_control_error"),
        error_code=doc.get("error_code"),
        error_message=doc.get("error_message"),
        manual_share_data=doc.get("manual_share_data"),
        scheduled_for=doc.get("scheduled_for"),
        requested_at=doc.get("requested_at") or doc.get("created_at"),
        started_at=doc.get("started_at"),
        upload_started_at=doc.get("upload_started_at"),
        upload_completed_at=doc.get("upload_completed_at"),
        published_at=doc.get("published_at") or (doc.get("completed_at") if doc.get("status") == PublishJobStatus.PUBLISHED.value else None),
        completed_at=doc.get("completed_at"),
        upload_progress_pct=doc.get("upload_progress_pct"),
        processing_stage=doc.get("processing_stage"),
        status_message=doc.get("status_message"),
        provider_upload_status=doc.get("provider_upload_status"),
        provider_processing_status=doc.get("provider_processing_status"),
        provider_visibility_status=doc.get("provider_visibility_status"),
        verify_attempts=int(doc.get("verify_attempts", 0)),
        next_verify_at=doc.get("next_verify_at"),
        created_at=doc["created_at"],
        updated_at=doc["updated_at"],
    )


def _select_media_object_for_platform(m: dict[str, Any], platform: str) -> dict[str, Any]:
    """Choose highest-quality compatible object key for the target social platform."""
    is_edited = m.get("purpose") == "edited_variant"
    needs_ig_jpeg = (
        not is_edited
        and platform == SocialPlatform.INSTAGRAM.value
        and m.get("media_type") == "image"
        and m.get("mime_type") != "image/jpeg"
        and bool(m.get("processed_key"))
    )
    selected_key = m["processed_key"] if needs_ig_jpeg else m["object_key"]
    selected_mime = "image/jpeg" if needs_ig_jpeg else m["mime_type"]
    selected_size = (
        m.get("processed_size_bytes") or m["file_size_bytes"]
        if needs_ig_jpeg or is_edited
        else m["file_size_bytes"]
    )
    variant_kind = (
        "edited_variant"
        if is_edited
        else ("platform_jpeg_derivative" if needs_ig_jpeg else "original")
    )
    return {
        "id": str(m["_id"]),
        "object_key": selected_key,
        "original_object_key": m["object_key"],
        "thumbnail_key": m.get("thumbnail_key"),
        "variant_kind": variant_kind,
        "media_type": m["media_type"],
        "mime_type": selected_mime,
        "original_mime_type": m["mime_type"],
        "file_size_bytes": selected_size,
        "original_file_size_bytes": m["file_size_bytes"],
        "width": m.get("width"),
        "height": m.get("height"),
        "duration_seconds": m.get("duration_seconds"),
        "filename": m["filename"],
    }


def build_snapshot_for_variant(
    *,
    variant: dict[str, Any],
    account: dict[str, Any],
    media_items: list[dict[str, Any]],
) -> dict[str, Any]:
    """Create an immutable publishing snapshot so post edits cannot mutate queued jobs."""
    return {
        "variant_id": str(variant["_id"]),
        "platform": variant["platform"],
        "account_type": variant["account_type"],
        "platform_account_id": account["platform_account_id"],
        "username": account["username"],
        "display_name": account.get("display_name"),
        "caption": variant.get("caption", ""),
        "title": variant.get("title"),
        "hashtags": list(variant.get("hashtags", [])),
        "tags": list(variant.get("tags", [])),
        "alt_text": variant.get("alt_text"),
        "call_to_action": variant.get("call_to_action"),
        "privacy_status": (
            variant.get("privacy_status")
            or ("private" if variant["platform"] == SocialPlatform.YOUTUBE.value else None)
        ),
        "recipient_phone": variant.get("recipient_phone"),
        "template_name": variant.get("template_name"),
        "template_language": variant.get("template_language"),
        "template_components": list(variant.get("template_components") or []),
        "whatsapp_consent_confirmed": bool(variant.get("whatsapp_consent_confirmed", False)),
        "whatsapp_window_confirmed": bool(variant.get("whatsapp_window_confirmed", False)),
        "parse_mode": variant.get("parse_mode"),
        "post_format": variant.get("post_format", "post"),
        "content_type": variant.get("content_type"),
        "first_comment": variant.get("first_comment"),
        "location": variant.get("location"),
        "location_id": variant.get("location_id"),
        "share_to_feed": bool(variant.get("share_to_feed", True)),
        "collaborators": list(variant.get("collaborators") or []),
        "is_ai_generated": bool(variant.get("is_ai_generated", False)),
        "disable_comments": bool(variant.get("disable_comments", False)),
        "hide_like_and_view_counts": bool(variant.get("hide_like_and_view_counts", False)),
        "thumb_offset_ms": variant.get("thumb_offset_ms"),
        "cover_media_id": (str(variant["cover_media_id"]) if variant.get("cover_media_id") else None),
        "media_alt_texts": dict(variant.get("media_alt_texts") or {}),
        "link_url": variant.get("link_url"),
        "board_id": variant.get("board_id"),
        "board_section_id": variant.get("board_section_id"),
        "category_id": variant.get("category_id"),
        "default_language": variant.get("default_language"),
        "recording_date": variant.get("recording_date"),
        "playlist_id": variant.get("playlist_id"),
        "made_for_kids": variant.get("made_for_kids"),
        "embeddable": bool(variant.get("embeddable", True)),
        "public_stats_viewable": bool(variant.get("public_stats_viewable", True)),
        "license": variant.get("license"),
        "visibility": variant.get("visibility"),
        "disable_reshare": bool(variant.get("disable_reshare", False)),
        "reply_settings": variant.get("reply_settings"),
        "platform_settings": dict(variant.get("platform_settings") or {}),
        "media_ids": [str(m["_id"]) for m in media_items],
        "media_objects": [
            _select_media_object_for_platform(m, str(variant["platform"])) for m in media_items
        ],
    }


def dispatch_job_via_outbox_sync(db: Database, outbox_id: ObjectId, job_id: str) -> None:
    """Best-effort dispatch to Celery worker; Beat reconciler picks up failures automatically."""
    from app.workers.publish_tasks import execute_publish_job

    now = utc_now()
    try:
        execute_publish_job.delay(job_id)
        db[Collections.JOB_OUTBOX].update_one(
            {"_id": outbox_id},
            {"$set": {"status": OutboxStatus.DISPATCHED, "dispatched_at": now, "updated_at": now}},
        )
    except Exception as exc:
        logger.warning("outbox_dispatch_deferred", job_id=job_id, error=str(exc))
        db[Collections.JOB_OUTBOX].update_one(
            {"_id": outbox_id},
            {
                "$inc": {"attempts": 1},
                "$set": {"last_error": str(exc)[:300], "updated_at": now},
            },
        )


def compute_overall_post_status(jobs: list[dict[str, Any]]) -> PostStatus:
    if not jobs:
        return PostStatus.FAILED
    statuses = [j["status"] for j in jobs]
    non_skipped = [s for s in statuses if s != PublishJobStatus.SKIPPED.value]
    if not non_skipped:
        return PostStatus.CANCELLED
    if any(s in _ACTIVE_JOB_STATUSES for s in non_skipped):
        return PostStatus.PUBLISHING
    published_count = sum(1 for s in non_skipped if s == PublishJobStatus.PUBLISHED.value)
    cancelled_count = sum(1 for s in non_skipped if s == PublishJobStatus.CANCELLED.value)
    if published_count == len(non_skipped):
        return PostStatus.PUBLISHED
    if published_count > 0:
        return PostStatus.PARTIALLY_PUBLISHED
    if cancelled_count == len(non_skipped):
        return PostStatus.CANCELLED
    return PostStatus.FAILED


class PublishService:
    """Orchestrates confirmation, immutable snapshots, outbox durability, retries, and status."""

    def __init__(
        self,
        db: AsyncDatabase,
        redis_mgr: RedisManager,
        settings: Settings | None = None,
    ) -> None:
        self.db = db
        self.redis_mgr = redis_mgr
        self.settings = settings or get_settings()
        self.posts = PostRepository(db)
        self.variants = PostVariantRepository(db)
        self.accounts = SocialAccountRepository(db)
        self.media_repo = MediaRepository(db)
        self.jobs = PublishJobRepository(db)
        self.attempts = PublishAttemptRepository(db)
        self.outbox = JobOutboxRepository(db)
        self.scheduled_posts = ScheduledPostRepository(db)
        self.activity_logs = ActivityLogRepository(db)
        self.preview_service = PreviewService(self.settings)

    def _build_status_response(
        self,
        post_id: ObjectId,
        post_status: PostStatus,
        operation_id: str | None,
        jobs: list[dict[str, Any]],
    ) -> PublishStatusResponse:
        completed = sum(1 for j in jobs if j["status"] == PublishJobStatus.PUBLISHED.value)
        processing = sum(1 for j in jobs if j["status"] == PublishJobStatus.PROCESSING.value)
        failed = sum(
            1
            for j in jobs
            if j["status"] in (PublishJobStatus.FAILED.value, PublishJobStatus.UNKNOWN.value)
        )
        pending = sum(1 for j in jobs if j["status"] in _ACTIVE_JOB_STATUSES)
        skipped = sum(1 for j in jobs if j["status"] == PublishJobStatus.SKIPPED.value)
        req_times: list[datetime] = [
            ts
            for j in jobs
            if isinstance((ts := j.get("requested_at") or j.get("created_at")), datetime)
        ]
        upd_times: list[datetime] = [
            ts for j in jobs if isinstance((ts := j.get("updated_at")), datetime)
        ]
        return PublishStatusResponse(
            post_id=str(post_id),
            post_status=post_status,
            operation_id=operation_id,
            total_jobs=len(jobs),
            completed_jobs=completed,
            processing_jobs=processing,
            failed_jobs=failed,
            pending_jobs=pending,
            skipped_jobs=skipped,
            requested_at=min(req_times) if req_times else None,
            updated_at=max(upd_times) if upd_times else None,
            jobs=[_job_doc_to_out(j) for j in jobs],
        )

    async def initiate_publish(
        self,
        *,
        user_id: ObjectId,
        post_id: str,
        payload: PublishConfirmRequest,
    ) -> PublishStatusResponse:
        confirmed = payload.confirm_publish is True or (
            payload.confirm_publish is None and payload.publish_now is True
        )
        if not confirmed:
            raise ValidationException(
                message="Explicit confirmation (confirm_publish=true or publish_now=true) is required before publishing.",
                code=ErrorCode.CONFIRMATION_REQUIRED,
            )

        doc = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Post not found.")

        # Idempotent client key guard against rapid double-submissions
        if payload.idempotency_key:
            existing_jobs = await self.jobs.col.find(
                {
                    "user_id": user_id,
                    "post_id": checked["_id"],
                    "client_idempotency_key": payload.idempotency_key,
                }
            ).to_list(length=50)
            if existing_jobs:
                op_id = existing_jobs[0]["operation_id"]
                return self._build_status_response(
                    checked["_id"], PostStatus(checked["status"]), op_id, existing_jobs
                )

        current_version = int(checked.get("version", 1))
        if payload.expected_version is not None and current_version != payload.expected_version:
            raise VersionConflictException()
        target_version = payload.expected_version if payload.expected_version is not None else current_version

        if checked["status"] == PostStatus.PUBLISHING:
            raise ConflictException(message="Publishing is already in progress for this post.")
        if checked["status"] == PostStatus.PUBLISHED:
            raise ConflictException(
                message=(
                    "This post has already been published. Duplicate publishing is prevented; "
                    "duplicate the post as a new draft before publishing again."
                )
            )
        if checked["status"] == PostStatus.PARTIALLY_PUBLISHED:
            raise ConflictException(
                message=(
                    "This post is partially published. Use Retry Failed Accounts to retry only failed destinations "
                    "without duplicating already-published posts."
                )
            )

        variants = await self.variants.list_for_post(user_id, checked["_id"])
        enabled_variants = [v for v in variants if v.get("enabled", True)]
        skipped_variants: list[dict[str, Any]] = []
        if payload.platforms is not None or payload.account_ids is not None:
            wanted_platforms = (
                {p.value for p in payload.platforms} if payload.platforms is not None else None
            )
            wanted_accounts = (
                set(payload.account_ids) if payload.account_ids is not None else None
            )
            selected: list[dict[str, Any]] = []
            for v in enabled_variants:
                matches_platform = wanted_platforms is None or v["platform"] in wanted_platforms
                matches_account = (
                    wanted_accounts is None or str(v["social_account_id"]) in wanted_accounts
                )
                if matches_platform and matches_account:
                    selected.append(v)
                else:
                    skipped_variants.append(v)
            enabled_variants = selected

        if not enabled_variants:
            raise ValidationException(
                message="No enabled destination accounts selected for publishing."
            )

        # Validate account ownership & connection status
        accounts = await self.accounts.find_many_owned(
            user_id, [v["social_account_id"] for v in enabled_variants]
        )
        acct_map = {str(a["_id"]): a for a in accounts}
        needed_acct_ids = {str(v["social_account_id"]) for v in enabled_variants}
        if len(acct_map) != len(needed_acct_ids):
            raise ValidationException(
                message="One or more destination social accounts are unavailable or disconnected."
            )

        for acct in accounts:
            if acct.get("status") != ConnectionStatus.CONNECTED:
                raise ValidationException(
                    message=f"Account '{acct.get('display_name')}' is in status '{acct.get('status')}'. Reconnect or validate before publishing."
                )

        # Validate media ownership & readiness
        all_media_ids = list({str(mid) for v in enabled_variants for mid in v.get("media_ids", [])})
        media_docs = (
            await self.media_repo.find_many_owned(user_id, all_media_ids) if all_media_ids else []
        )
        if len(media_docs) != len(all_media_ids):
            raise ValidationException(message="One or more referenced media files are missing.")
        media_map = {str(m["_id"]): m for m in media_docs}

        # Validate every destination variant against official platform rules
        validation_failures: list[dict[str, Any]] = []
        for v in enabled_variants:
            acct = acct_map[str(v["social_account_id"])]
            v_media = [media_map[str(mid)] for mid in v.get("media_ids", [])]
            is_valid, errs, _ = self.preview_service.validate_variant(
                variant=v, account=acct, media_items=v_media
            )
            if not is_valid:
                validation_failures.append(
                    {
                        "platform": v["platform"],
                        "social_account_id": str(v["social_account_id"]),
                        "errors": errs,
                    }
                )
        if validation_failures:
            raise ValidationException(
                message="One or more platform variants failed validation.",
                details=validation_failures,
            )

        now = utc_now()
        operation_id = uuid.uuid4().hex

        updated_post = await self.db[Collections.POSTS].find_one_and_update(
            {
                "_id": checked["_id"],
                "user_id": user_id,
                "version": target_version,
                "status": {"$nin": [PostStatus.PUBLISHING, PostStatus.PUBLISHED]},
            },
            {
                "$set": {
                    "status": PostStatus.PUBLISHING,
                    "confirmed_version": target_version,
                    "confirmed_at": now,
                    "latest_operation_id": operation_id,
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if updated_post is None:
            raise VersionConflictException()

        if checked["status"] == PostStatus.SCHEDULED:
            await self.scheduled_posts.cancel_active_for_post(user_id, checked["_id"])

        created_jobs, outbox_entries = await self._create_jobs_and_outbox(
            user_id=user_id,
            post=updated_post,
            variants=enabled_variants,
            acct_map=acct_map,
            media_map=media_map,
            operation_id=operation_id,
            client_idempotency_key=payload.idempotency_key,
            scheduled_for=None,
        )
        if skipped_variants:
            skipped_jobs = await self._create_skipped_jobs(
                user_id=user_id,
                post=updated_post,
                skipped_variants=skipped_variants,
                operation_id=operation_id,
                client_idempotency_key=payload.idempotency_key,
            )
            created_jobs.extend(skipped_jobs)

        await self._dispatch_outbox_entries(outbox_entries)
        await self.redis_mgr.publish_user_event(
            str(user_id),
            "post.queued",
            {
                "post_id": str(updated_post["_id"]),
                "operation_id": operation_id,
                "job_count": len(created_jobs),
            },
        )
        await self.activity_logs.record(
            user_id=user_id,
            action="post.publish_initiated",
            resource_type="post",
            resource_id=str(updated_post["_id"]),
            metadata={"operation_id": operation_id, "jobs": len(created_jobs)},
        )

        return self._build_status_response(
            updated_post["_id"], PostStatus.PUBLISHING, operation_id, created_jobs
        )

    async def _create_skipped_jobs(
        self,
        *,
        user_id: ObjectId,
        post: dict[str, Any],
        skipped_variants: list[dict[str, Any]],
        operation_id: str,
        client_idempotency_key: str | None,
    ) -> list[dict[str, Any]]:
        now = utc_now()
        skipped_jobs: list[dict[str, Any]] = []
        for variant in skipped_variants:
            acct_oid = variant["social_account_id"]
            job_doc = await self.jobs.insert_one(
                {
                    "user_id": user_id,
                    "post_id": post["_id"],
                    "variant_id": variant["_id"],
                    "social_account_id": acct_oid,
                    "platform": variant["platform"],
                    "operation_id": operation_id,
                    "idempotency_key": f"{operation_id}:{acct_oid}",
                    "client_idempotency_key": client_idempotency_key,
                    "snapshot": {"caption": variant.get("caption") or ""},
                    "status": PublishJobStatus.SKIPPED,
                    "attempt_count": 0,
                    "max_attempts": 0,
                    "worker_id": None,
                    "lease_expires_at": None,
                    "external_post_id": None,
                    "external_post_url": None,
                    "error_code": "EXCLUDED_BY_FILTER",
                    "error_message": "Skipped because destination was excluded from selected platforms/accounts.",
                    "manual_share_data": None,
                    "scheduled_for": None,
                    "started_at": now,
                    "completed_at": now,
                }
            )
            skipped_jobs.append(job_doc)
        return skipped_jobs

    async def _create_jobs_and_outbox(
        self,
        *,
        user_id: ObjectId,
        post: dict[str, Any],
        variants: list[dict[str, Any]],
        acct_map: dict[str, dict[str, Any]],
        media_map: dict[str, dict[str, Any]],
        operation_id: str,
        client_idempotency_key: str | None,
        scheduled_for: datetime | None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        now = utc_now()
        created_jobs: list[dict[str, Any]] = []
        outbox_entries: list[dict[str, Any]] = []

        for variant in variants:
            acct = acct_map[str(variant["social_account_id"])]
            v_media = [media_map[str(mid)] for mid in variant.get("media_ids", [])]
            snapshot = build_snapshot_for_variant(
                variant=variant, account=acct, media_items=v_media
            )
            job_doc = await self.jobs.insert_one(
                {
                    "user_id": user_id,
                    "post_id": post["_id"],
                    "variant_id": variant["_id"],
                    "social_account_id": acct["_id"],
                    "platform": variant["platform"],
                    "account_username": acct.get("username"),
                    "account_display_name": acct.get("display_name"),
                    "account_profile_image_url": acct.get("profile_image_url"),
                    "post_format": variant.get("post_format", "post"),
                    "content_type": variant.get("content_type"),
                    "operation_id": operation_id,
                    "idempotency_key": f"{operation_id}:{acct['_id']}",
                    "client_idempotency_key": client_idempotency_key,
                    "snapshot": snapshot,
                    "status": PublishJobStatus.QUEUED,
                    "attempt_count": 0,
                    "max_attempts": 3,
                    "worker_id": None,
                    "lease_expires_at": None,
                    "external_post_id": None,
                    "external_post_url": None,
                    "error_code": None,
                    "error_message": None,
                    "manual_share_data": None,
                    "scheduled_for": scheduled_for,
                    "requested_at": now,
                    "started_at": None,
                    "upload_started_at": None,
                    "upload_completed_at": None,
                    "published_at": None,
                    "completed_at": None,
                    "upload_progress_pct": None,
                    "processing_stage": "queued",
                    "status_message": "Queued for publishing...",
                    "provider_upload_status": None,
                    "provider_processing_status": None,
                    "provider_visibility_status": None,
                    "verify_attempts": 0,
                    "next_verify_at": None,
                }
            )
            created_jobs.append(job_doc)

            outbox_doc = await self.outbox.insert_one(
                {
                    "job_id": job_doc["_id"],
                    "user_id": user_id,
                    "post_id": post["_id"],
                    "task_name": "app.workers.publish_tasks.execute_publish_job",
                    "queue_name": "publishing",
                    "payload": {"job_id": str(job_doc["_id"])},
                    "status": OutboxStatus.PENDING,
                    "attempts": 0,
                    "next_attempt_at": now,
                    "dispatched_at": None,
                    "last_error": None,
                }
            )
            outbox_entries.append(outbox_doc)
        return created_jobs, outbox_entries

    async def _dispatch_outbox_entries(self, outbox_entries: list[dict[str, Any]]) -> None:
        from app.workers.celery_app import celery_app
        from app.workers.publish_tasks import execute_publish_job

        if not outbox_entries:
            return

        use_dev_fallback = False
        if not self.settings.is_test and not self.settings.CELERY_TASK_ALWAYS_EAGER:
            worker_online = False
            try:
                hb = await self.redis_mgr.get_async_client().get("worker:celery:heartbeat")
                if hb:
                    worker_online = True
                else:
                    ping_res = await asyncio.to_thread(lambda: celery_app.control.ping(timeout=0.5))
                    worker_online = bool(ping_res)
            except Exception:
                worker_online = False
            if not worker_online and self.settings.is_development:
                use_dev_fallback = True

        for entry in outbox_entries:
            job_id_str = str(entry["job_id"])
            try:
                if use_dev_fallback:
                    logger.info(
                        "celery_worker_offline_using_dev_thread_fallback",
                        job_id=job_id_str,
                    )
                    _schedule_dev_publish_thread(job_id_str)
                else:
                    execute_publish_job.delay(job_id_str)
                await self.outbox.mark_dispatched(entry["_id"])
            except Exception as exc:
                logger.warning("async_outbox_dispatch_failed", job_id=job_id_str, error=str(exc))
                await self.outbox.mark_dispatch_failed(entry["_id"], str(exc), utc_now())

    async def retry_failed_jobs(
        self,
        *,
        user_id: ObjectId,
        post_id: str,
        payload: RetryPublishRequest | None = None,
    ) -> PublishStatusResponse:
        doc = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Post not found.")

        latest_op_id = checked.get("latest_operation_id")
        if not latest_op_id:
            raise ValidationException(
                message="No previous publishing operation exists for this post."
            )

        jobs = await self.jobs.list_for_post(user_id, checked["_id"], operation_id=latest_op_id)
        wanted_ids = set(payload.job_ids) if payload and payload.job_ids else None

        # Only retry explicit FAILED jobs; NEVER republish PUBLISHED or blindly retry UNKNOWN
        retryable_jobs = [
            j
            for j in jobs
            if j["status"] == PublishJobStatus.FAILED.value
            and (wanted_ids is None or str(j["_id"]) in wanted_ids)
        ]
        if not retryable_jobs:
            raise ValidationException(
                message="No failed publishing jobs are eligible for retry (already published or unknown jobs are skipped)."
            )

        now = utc_now()
        await self.db[Collections.POSTS].update_one(
            {"_id": checked["_id"], "user_id": user_id},
            {"$set": {"status": PostStatus.PUBLISHING, "updated_at": now}},
        )

        # Hydrate latest variant/account/media snapshots for failed jobs so fixes apply safely on retry
        latest_variants = {
            str(v["_id"]): v for v in await self.variants.list_for_post(user_id, checked["_id"])
        }
        acct_docs = await self.accounts.find_many_owned(
            user_id, [j["social_account_id"] for j in retryable_jobs]
        )
        acct_map = {str(a["_id"]): a for a in acct_docs}
        retry_media_ids = list(
            {
                str(mid)
                for j in retryable_jobs
                for mid in (
                    (latest_variants.get(str(j["variant_id"])) or {}).get("media_ids") or []
                )
            }
        )
        media_docs = (
            await self.media_repo.find_many_owned(user_id, retry_media_ids)
            if retry_media_ids
            else []
        )
        media_map = {str(m["_id"]): m for m in media_docs}

        outbox_entries: list[dict[str, Any]] = []
        for job in retryable_jobs:
            job_set: dict[str, Any] = {
                "status": PublishJobStatus.QUEUED,
                "lease_expires_at": None,
                "error_code": None,
                "error_message": None,
                "upload_progress_pct": None,
                "processing_stage": "queued",
                "status_message": "Queued for retry...",
                "completed_at": None,
                "next_verify_at": None,
                "verify_attempts": 0,
                "max_attempts": int(job.get("attempt_count", 0)) + 2,
                "updated_at": now,
            }
            if job.get("error_code") in (
                "YOUTUBE_UPLOAD_REJECTED",
                "YOUTUBE_PROCESSING_FAILED",
                "INSTAGRAM_CONTAINER_FAILED",
                "FACEBOOK_VIDEO_PROCESSING_FAILED",
            ):
                job_set["external_post_id"] = None
                job_set["creation_id"] = None
            cur_variant = latest_variants.get(str(job["variant_id"]))
            cur_acct = acct_map.get(str(job["social_account_id"]))
            if cur_variant and cur_acct:
                cur_media = [
                    media_map[str(mid)]
                    for mid in cur_variant.get("media_ids", [])
                    if str(mid) in media_map
                ]
                is_valid, errs, _ = self.preview_service.validate_variant(
                    variant=cur_variant, account=cur_acct, media_items=cur_media
                )
                if not is_valid:
                    raise ValidationException(
                        message="; ".join(errs),
                        details={"variant_id": str(cur_variant["_id"]), "errors": errs},
                    )
                job_set["snapshot"] = build_snapshot_for_variant(
                    variant=cur_variant, account=cur_acct, media_items=cur_media
                )
                job_set["post_format"] = cur_variant.get("post_format", "post")
                job_set["account_username"] = cur_acct.get("username")
                job_set["account_display_name"] = cur_acct.get("display_name")

            await self.db[Collections.PUBLISH_JOBS].update_one(
                {"_id": job["_id"], "user_id": user_id, "status": PublishJobStatus.FAILED},
                {"$set": job_set},
            )
            outbox_doc = await self.db[Collections.JOB_OUTBOX].find_one_and_update(
                {"job_id": job["_id"]},
                {
                    "$set": {
                        "status": OutboxStatus.PENDING,
                        "next_attempt_at": now,
                        "updated_at": now,
                    },
                    "$setOnInsert": {
                        "user_id": user_id,
                        "post_id": checked["_id"],
                        "task_name": "app.workers.publish_tasks.execute_publish_job",
                        "queue_name": "publishing",
                        "payload": {"job_id": str(job["_id"])},
                        "attempts": 0,
                        "created_at": now,
                    },
                },
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
            assert outbox_doc is not None
            outbox_entries.append(outbox_doc)

        await self._dispatch_outbox_entries(outbox_entries)
        refreshed_jobs = await self.jobs.list_for_post(
            user_id, checked["_id"], operation_id=latest_op_id
        )
        return self._build_status_response(
            checked["_id"], PostStatus.PUBLISHING, latest_op_id, refreshed_jobs
        )

    async def get_publish_status(self, user_id: ObjectId, post_id: str) -> PublishStatusResponse:
        doc = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Post not found.")
        op_id = checked.get("latest_operation_id")
        jobs = (
            await self.jobs.list_for_post(user_id, checked["_id"], operation_id=op_id)
            if op_id
            else []
        )
        return self._build_status_response(
            checked["_id"], PostStatus(checked["status"]), op_id, jobs
        )

    async def cancel_post_publishing(
        self, user_id: ObjectId, post_id: str
    ) -> PublishStatusResponse:
        doc = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Post not found.")

        await self.scheduled_posts.cancel_active_for_post(user_id, checked["_id"])
        await self.jobs.cancel_pending_for_post(user_id, checked["_id"])

        op_id = checked.get("latest_operation_id")
        jobs = (
            await self.jobs.list_for_post(user_id, checked["_id"], operation_id=op_id)
            if op_id
            else []
        )
        new_status = compute_overall_post_status(jobs) if jobs else PostStatus.CANCELLED
        if new_status == PostStatus.FAILED and not jobs:
            new_status = PostStatus.CANCELLED

        await self.db[Collections.POSTS].update_one(
            {"_id": checked["_id"], "user_id": user_id},
            {"$set": {"status": new_status, "updated_at": utc_now()}},
        )
        return self._build_status_response(checked["_id"], new_status, op_id, jobs)

    async def get_job(self, user_id: ObjectId, job_id: str) -> PublishJobOut:
        job_doc = await self.jobs.find_owned_by_id(job_id, user_id)
        checked = assert_resource_owner(
            job_doc, user_id, not_found_message="Publishing job not found."
        )
        return _job_doc_to_out(checked)

    async def list_job_attempts(self, user_id: ObjectId, job_id: str) -> list[dict[str, Any]]:
        job_doc = await self.jobs.find_owned_by_id(job_id, user_id)
        checked = assert_resource_owner(
            job_doc, user_id, not_found_message="Publishing job not found."
        )
        docs = await self.attempts.list_for_job(user_id, checked["_id"])
        from app.core.database import serialize_doc

        return [serialize_doc(d) for d in docs if d is not None]
