import inspect
import secrets
import socket
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any, cast

from bson import ObjectId
from celery.exceptions import MaxRetriesExceededError
from pymongo import ReturnDocument
from pymongo.database import Database

from app.core.config import get_settings
from app.core.constants import PLATFORM_CAPABILITIES
from app.core.database import Collections, get_db_manager, to_object_id
from app.core.logging import get_logger
from app.core.redis import RedisManager, get_redis_manager
from app.enums.notification import NotificationChannel, NotificationType
from app.enums.post import PostStatus, PublishJobStatus, ScheduledPostStatus
from app.enums.social import ConnectionStatus, SocialPlatform
from app.integrations.base import PublishOutcome
from app.integrations.registry import get_social_adapter
from app.services.publish_service import compute_overall_post_status
from app.services.storage_service import R2StorageService
from app.services.token_service import TokenService
from app.utils.time import utc_now
from app.workers.celery_app import celery_app

logger = get_logger(__name__)


def _finalize_post_if_operation_complete(
    db: Database,
    redis_mgr: RedisManager,
    *,
    user_id: ObjectId,
    post_id: ObjectId,
    operation_id: str,
) -> None:
    jobs = list(
        db[Collections.PUBLISH_JOBS].find(
            {"user_id": user_id, "post_id": post_id, "operation_id": operation_id}
        )
    )
    overall = compute_overall_post_status(jobs)
    if overall == PostStatus.PUBLISHING:
        return

    now = utc_now()
    updates: dict[str, Any] = {"status": overall, "updated_at": now}
    if overall in (PostStatus.PUBLISHED, PostStatus.PARTIALLY_PUBLISHED):
        updates["published_at"] = now

    db[Collections.POSTS].update_one(
        {"_id": post_id, "user_id": user_id},
        {"$set": updates},
    )
    db[Collections.SCHEDULED_POSTS].update_many(
        {
            "post_id": post_id,
            "$or": [
                {"operation_id": operation_id, "status": ScheduledPostStatus.TRIGGERED},
                {"status": ScheduledPostStatus.FAILED},
            ],
        },
        {
            "$set": {
                "status": (
                    ScheduledPostStatus.COMPLETED
                    if overall in (PostStatus.PUBLISHED, PostStatus.PARTIALLY_PUBLISHED)
                    else ScheduledPostStatus.FAILED
                ),
                "updated_at": now,
            }
        },
    )

    if overall == PostStatus.PUBLISHED:
        notif_type = NotificationType.PUBLISH_SUCCESS
        title = "Post published successfully"
        msg = f"All {len(jobs)} destination accounts published successfully."
        event_name = "post.completed"
    elif overall == PostStatus.PARTIALLY_PUBLISHED:
        notif_type = NotificationType.PARTIAL_PUBLISH
        pub_cnt = sum(1 for j in jobs if j["status"] == PublishJobStatus.PUBLISHED.value)
        title = "Post partially published"
        msg = f"{pub_cnt} of {len(jobs)} destination accounts succeeded; failed destinations can be retried."
        event_name = "post.partially_published"
    else:
        notif_type = NotificationType.PUBLISH_FAILURE
        title = "Post publishing failed"
        msg = "None of the selected destination accounts could be published."
        event_name = "post.completed"

    db[Collections.NOTIFICATIONS].insert_one(
        {
            "user_id": user_id,
            "type": notif_type,
            "channel": NotificationChannel.IN_APP,
            "title": title,
            "message": msg,
            "is_read": False,
            "read_at": None,
            "metadata": {
                "post_id": str(post_id),
                "operation_id": operation_id,
                "status": overall.value,
            },
            "created_at": now,
            "updated_at": now,
        }
    )
    db[Collections.ACTIVITY_LOGS].insert_one(
        {
            "user_id": user_id,
            "action": f"post.{overall.value}",
            "resource_type": "post",
            "resource_id": str(post_id),
            "metadata": {"operation_id": operation_id, "job_count": len(jobs)},
            "ip_address": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    logger.info(
        "post_publish_operation_finalized",
        post_id=str(post_id),
        operation_id=operation_id,
        post_status=overall.value,
        job_count=len(jobs),
    )

    redis_mgr.publish_user_event_sync(
        str(user_id),
        event_name,
        {
            "post_id": str(post_id),
            "operation_id": operation_id,
            "post_status": overall.value,
        },
    )


def _record_attempt(
    db: Database,
    *,
    job: dict[str, Any],
    attempt_number: int,
    status: PublishJobStatus,
    started_at: Any,
    outcome: PublishOutcome | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    duration_ms: int | None = None,
) -> None:
    now = utc_now()
    db[Collections.PUBLISH_ATTEMPTS].update_one(
        {"job_id": job["_id"], "attempt_number": attempt_number},
        {
            "$set": {
                "user_id": job["user_id"],
                "post_id": job["post_id"],
                "social_account_id": job["social_account_id"],
                "platform": job["platform"],
                "status": status,
                "http_status": outcome.http_status if outcome else None,
                "provider_request_id": outcome.provider_request_id if outcome else None,
                "external_post_id": outcome.external_post_id if outcome else None,
                "error_code": (outcome.error_code if outcome else None) or error_code,
                "error_message": (outcome.error_message if outcome else None) or error_message,
                "duration_ms": duration_ms,
                "started_at": started_at,
                "finished_at": now,
                "updated_at": now,
            },
            "$setOnInsert": {"created_at": now},
        },
        upsert=True,
    )


def _verify_backoff_seconds(verify_attempt: int) -> int:
    schedule = (5, 10, 15, 25, 35, 45, 60, 60, 90, 90, 120)
    idx = max(0, min(verify_attempt - 1, len(schedule) - 1))
    return schedule[idx]


_MAX_VERIFY_ATTEMPTS = 30


def _emit_job_event(
    redis_mgr: RedisManager,
    *,
    user_id: ObjectId,
    event_name: str,
    post_id: ObjectId,
    job_id: str,
    platform: SocialPlatform,
    status: str | None = None,
    status_message: str | None = None,
    upload_progress_pct: int | None = None,
    external_post_id: str | None = None,
    external_post_url: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    retry_after: int | None = None,
) -> None:
    payload: dict[str, Any] = {
        "post_id": str(post_id),
        "job_id": job_id,
        "platform": platform.value,
    }
    if status is not None:
        payload["status"] = status
    if status_message is not None:
        payload["status_message"] = status_message
    if upload_progress_pct is not None:
        payload["upload_progress_pct"] = upload_progress_pct
    if external_post_id is not None:
        payload["external_post_id"] = external_post_id
    if external_post_url is not None:
        payload["external_post_url"] = external_post_url
    if error_code is not None:
        payload["error_code"] = error_code
    if error_message is not None:
        payload["error_message"] = error_message
    if retry_after is not None:
        payload["retry_after"] = retry_after
    redis_mgr.publish_user_event_sync(str(user_id), event_name, payload)


def _schedule_initial_analytics_sync(
    *,
    job_id: str,
    adapter: Any,
    settings: Any,
    called_directly: bool,
) -> None:
    if not (
        adapter.capabilities.supports_analytics
        and settings.FEATURE_FLAGS.get("analytics_sync", True)
        and not settings.is_test
    ):
        return
    try:
        from app.workers.scheduled_tasks import sync_single_publication_analytics

        if not called_directly:
            sync_single_publication_analytics.apply_async(args=[job_id], countdown=90)
        else:
            import threading

            def _delayed_dev_analytics_sync() -> None:
                time.sleep(60)
                try:
                    sync_single_publication_analytics.run(job_id)
                except Exception as inner_exc:
                    logger.warning(
                        "dev_initial_analytics_sync_failed",
                        job_id=job_id,
                        error=str(inner_exc)[:200],
                    )

            threading.Thread(target=_delayed_dev_analytics_sync, daemon=True).start()
    except Exception as exc:
        logger.warning("initial_analytics_enqueue_skipped", job_id=job_id, error=str(exc))


def _apply_terminal_or_processing_outcome(
    *,
    db: Database,
    redis_mgr: RedisManager,
    settings: Any,
    adapter: Any,
    job: dict[str, Any],
    job_id: str,
    user_id: ObjectId,
    post_id: ObjectId,
    operation_id: str,
    platform: SocialPlatform,
    attempt_num: int,
    started_at: Any,
    duration_ms: int,
    outcome: PublishOutcome,
    called_directly: bool,
    task_always_eager: bool,
    retry_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    job_oid = job["_id"]
    now = utc_now()
    caps = PLATFORM_CAPABILITIES[platform]

    if outcome.success and outcome.processing_pending:
        verify_attempts = max(1, int(job.get("verify_attempts") or 0))
        if verify_attempts > _MAX_VERIFY_ATTEMPTS:
            db[Collections.PUBLISH_JOBS].update_one(
                {"_id": job_oid},
                {
                    "$set": {
                        "status": PublishJobStatus.UNKNOWN,
                        "lease_expires_at": None,
                        "next_verify_at": None,
                        "processing_stage": "verification_timeout",
                        "error_code": "PROCESSING_VERIFICATION_TIMEOUT",
                        "error_message": (
                            f"{caps.display_name} is taking longer than expected to finish processing. "
                            "Check the original link or sync status in History."
                        ),
                        "completed_at": now,
                        "updated_at": now,
                    }
                },
            )
            _emit_job_event(
                redis_mgr,
                user_id=user_id,
                event_name="platform.failed",
                post_id=post_id,
                job_id=job_id,
                platform=platform,
                status=PublishJobStatus.UNKNOWN.value,
                error_code="PROCESSING_VERIFICATION_TIMEOUT",
                external_post_id=outcome.external_post_id or job.get("external_post_id"),
                external_post_url=outcome.external_post_url or job.get("external_post_url"),
            )
            _finalize_post_if_operation_complete(
                db, redis_mgr, user_id=user_id, post_id=post_id, operation_id=operation_id
            )
            return {"job_id": job_id, "status": "unknown"}

        delay = _verify_backoff_seconds(verify_attempts)
        next_verify = now + timedelta(seconds=delay)
        ext_id = outcome.external_post_id or job.get("external_post_id")
        ext_url = outcome.external_post_url or job.get("external_post_url")
        c_id = outcome.creation_id or job.get("creation_id")
        msg = (
            outcome.status_message
            or (
                "Video uploaded successfully. YouTube is processing your video."
                if platform == SocialPlatform.YOUTUBE
                else f"Media uploaded. {caps.display_name} is processing your post..."
            )
        )
        proc_updates: dict[str, Any] = {
            "status": PublishJobStatus.PROCESSING,
            "lease_expires_at": None,
            "error_code": None,
            "error_message": None,
            "upload_completed_at": job.get("upload_completed_at") or now,
            "upload_progress_pct": (
                outcome.upload_progress_pct
                if outcome.upload_progress_pct is not None
                else (job.get("upload_progress_pct") or 100)
            ),
            "processing_stage": "provider_processing",
            "status_message": msg,
            "next_verify_at": next_verify,
            "updated_at": now,
        }
        if not job.get("verify_attempts"):
            proc_updates["verify_attempts"] = 1
        if ext_id:
            proc_updates["external_post_id"] = ext_id
        if ext_url:
            proc_updates["external_post_url"] = ext_url
        if c_id:
            proc_updates["creation_id"] = c_id
        if outcome.provider_upload_status is not None:
            proc_updates["provider_upload_status"] = outcome.provider_upload_status
        if outcome.provider_processing_status is not None:
            proc_updates["provider_processing_status"] = outcome.provider_processing_status
        if outcome.provider_visibility_status is not None:
            proc_updates["provider_visibility_status"] = outcome.provider_visibility_status

        db[Collections.PUBLISH_JOBS].update_one({"_id": job_oid}, {"$set": proc_updates})
        _emit_job_event(
            redis_mgr,
            user_id=user_id,
            event_name="platform.processing",
            post_id=post_id,
            job_id=job_id,
            platform=platform,
            status=PublishJobStatus.PROCESSING.value,
            status_message=msg,
            upload_progress_pct=proc_updates.get("upload_progress_pct"),
            external_post_id=ext_id,
            external_post_url=ext_url,
        )
        if not called_directly and not task_always_eager:
            verify_publish_job_status.apply_async(args=[job_id], countdown=delay)
        return {
            "job_id": job_id,
            "status": "processing",
            "verify_after": delay,
            "external_post_id": ext_id,
        }

    if outcome.success:
        extra = outcome.extra or {}
        final_msg = outcome.status_message or (
            "Video published successfully on YouTube."
            if platform == SocialPlatform.YOUTUBE
            else f"Published successfully on {caps.display_name}."
        )
        ext_id = outcome.external_post_id or job.get("external_post_id")
        ext_url = outcome.external_post_url or job.get("external_post_url")
        c_id = outcome.creation_id or job.get("creation_id")
        job_updates: dict[str, Any] = {
            "status": PublishJobStatus.PUBLISHED,
            "lease_expires_at": None,
            "next_verify_at": None,
            "external_post_id": ext_id,
            "external_post_url": ext_url,
            "error_code": None,
            "error_message": None,
            "upload_completed_at": job.get("upload_completed_at") or now,
            "published_at": now,
            "completed_at": now,
            "processing_stage": "published",
            "status_message": final_msg,
            "updated_at": now,
        }
        if outcome.upload_progress_pct is not None or job.get("upload_progress_pct") is not None:
            job_updates["upload_progress_pct"] = (
                outcome.upload_progress_pct if outcome.upload_progress_pct is not None else 100
            )
        if outcome.provider_upload_status is not None:
            job_updates["provider_upload_status"] = outcome.provider_upload_status
        if outcome.provider_processing_status is not None:
            job_updates["provider_processing_status"] = outcome.provider_processing_status
        if outcome.provider_visibility_status is not None:
            job_updates["provider_visibility_status"] = outcome.provider_visibility_status
        if c_id:
            job_updates["creation_id"] = c_id
        for k in (
            "first_comment_status",
            "first_comment_id",
            "first_comment_error",
            "comment_control_status",
            "comment_control_error",
            "provider_ids",
            "whatsapp_message_status",
            "whatsapp_message_type",
            "whatsapp_recipient_masked",
            "whatsapp_phone_number_id",
            "whatsapp_waba_id",
            "whatsapp_template_name",
        ):
            if k in extra:
                job_updates[k] = extra[k]
        if extra.get("whatsapp_message_status") == "accepted":
            job_updates["whatsapp_accepted_at"] = now
        db[Collections.PUBLISH_JOBS].update_one({"_id": job_oid}, {"$set": job_updates})
        _record_attempt(
            db,
            job=job,
            attempt_number=attempt_num,
            status=PublishJobStatus.PUBLISHED,
            started_at=started_at,
            outcome=outcome,
            duration_ms=duration_ms,
        )
        logger.info(
            "publish_job_succeeded",
            job_id=job_id,
            post_id=str(post_id),
            platform=platform.value,
            attempt_number=attempt_num,
            external_post_id=ext_id,
            external_post_url=ext_url,
            duration_ms=duration_ms,
        )
        _emit_job_event(
            redis_mgr,
            user_id=user_id,
            event_name="platform.published",
            post_id=post_id,
            job_id=job_id,
            platform=platform,
            status=PublishJobStatus.PUBLISHED.value,
            status_message=final_msg,
            upload_progress_pct=job_updates.get("upload_progress_pct"),
            external_post_id=ext_id,
            external_post_url=ext_url,
        )
        _finalize_post_if_operation_complete(
            db, redis_mgr, user_id=user_id, post_id=post_id, operation_id=operation_id
        )
        _schedule_initial_analytics_sync(
            job_id=job_id,
            adapter=adapter,
            settings=settings,
            called_directly=called_directly,
        )
        return {
            "job_id": job_id,
            "status": "published",
            "external_post_id": ext_id,
        }

    if outcome.ambiguous:
        db[Collections.PUBLISH_JOBS].update_one(
            {"_id": job_oid},
            {
                "$set": {
                    "status": PublishJobStatus.UNKNOWN,
                    "lease_expires_at": None,
                    "next_verify_at": None,
                    "processing_stage": "ambiguous",
                    "status_message": outcome.error_message,
                    "error_code": outcome.error_code or "PROVIDER_RESPONSE_LOST",
                    "error_message": outcome.error_message,
                    "completed_at": now,
                    "updated_at": now,
                }
            },
        )
        _record_attempt(
            db,
            job=job,
            attempt_number=attempt_num,
            status=PublishJobStatus.UNKNOWN,
            started_at=started_at,
            outcome=outcome,
            duration_ms=duration_ms,
        )
        logger.warning(
            "publish_job_ambiguous",
            job_id=job_id,
            post_id=str(post_id),
            platform=platform.value,
            attempt_number=attempt_num,
            error_code=outcome.error_code or "PROVIDER_RESPONSE_LOST",
            error_message=outcome.error_message,
        )
        _emit_job_event(
            redis_mgr,
            user_id=user_id,
            event_name="platform.failed",
            post_id=post_id,
            job_id=job_id,
            platform=platform,
            status=PublishJobStatus.UNKNOWN.value,
            error_code=outcome.error_code or "PROVIDER_RESPONSE_LOST",
            error_message=outcome.error_message,
        )
        _finalize_post_if_operation_complete(
            db, redis_mgr, user_id=user_id, post_id=post_id, operation_id=operation_id
        )
        return {"job_id": job_id, "status": "unknown"}

    if outcome.retryable and retry_fn is not None and attempt_num < int(job.get("max_attempts", 3)):
        delay = (
            outcome.retry_after_seconds
            if outcome.retry_after_seconds is not None
            else min(300, int((2**attempt_num) * 5 + secrets.randbelow(3000) / 1000.0))
        )
        db[Collections.PUBLISH_JOBS].update_one(
            {"_id": job_oid},
            {
                "$set": {
                    "status": PublishJobStatus.RETRYING,
                    "lease_expires_at": None,
                    "processing_stage": "retrying",
                    "status_message": outcome.error_message,
                    "error_code": outcome.error_code,
                    "error_message": outcome.error_message,
                    "updated_at": now,
                }
            },
        )
        _record_attempt(
            db,
            job=job,
            attempt_number=attempt_num,
            status=PublishJobStatus.RETRYING,
            started_at=started_at,
            outcome=outcome,
            duration_ms=duration_ms,
        )
        logger.warning(
            "publish_job_retrying",
            job_id=job_id,
            post_id=str(post_id),
            platform=platform.value,
            attempt_number=attempt_num,
            retry_delay=delay,
            http_status=outcome.http_status,
            error_code=outcome.error_code,
            error_message=outcome.error_message,
        )
        _emit_job_event(
            redis_mgr,
            user_id=user_id,
            event_name="platform.retrying",
            post_id=post_id,
            job_id=job_id,
            platform=platform,
            status=PublishJobStatus.RETRYING.value,
            status_message=outcome.error_message,
            retry_after=delay,
        )
        return retry_fn(
            countdown=delay,
            err_code=outcome.error_code or "RETRY_EXHAUSTED",
            err_msg=outcome.error_message or "Retry attempts exhausted.",
        )

    if outcome.error_code == "META_TOKEN_EXPIRED":
        db[Collections.SOCIAL_ACCOUNTS].update_one(
            {"_id": job["social_account_id"], "user_id": user_id},
            {
                "$set": {
                    "status": ConnectionStatus.EXPIRED,
                    "last_error": outcome.error_message or "Access token expired; reconnect required.",
                    "updated_at": now,
                }
            },
        )
    fail_updates: dict[str, Any] = {
        "status": PublishJobStatus.FAILED,
        "lease_expires_at": None,
        "next_verify_at": None,
        "processing_stage": "failed",
        "status_message": outcome.error_message,
        "error_code": outcome.error_code,
        "error_message": outcome.error_message,
        "manual_share_data": outcome.manual_share_data,
        "completed_at": now,
        "updated_at": now,
    }
    if outcome.external_post_id and not job.get("external_post_id"):
        fail_updates["external_post_id"] = outcome.external_post_id
    if outcome.external_post_url and not job.get("external_post_url"):
        fail_updates["external_post_url"] = outcome.external_post_url
    if outcome.creation_id and not job.get("creation_id"):
        fail_updates["creation_id"] = outcome.creation_id
    if outcome.provider_upload_status is not None:
        fail_updates["provider_upload_status"] = outcome.provider_upload_status
    if outcome.provider_processing_status is not None:
        fail_updates["provider_processing_status"] = outcome.provider_processing_status

    db[Collections.PUBLISH_JOBS].update_one({"_id": job_oid}, {"$set": fail_updates})
    _record_attempt(
        db,
        job=job,
        attempt_number=attempt_num,
        status=PublishJobStatus.FAILED,
        started_at=started_at,
        outcome=outcome,
        duration_ms=duration_ms,
    )
    logger.error(
        "publish_job_failed",
        job_id=job_id,
        post_id=str(post_id),
        platform=platform.value,
        attempt_number=attempt_num,
        http_status=outcome.http_status,
        error_code=outcome.error_code,
        error_message=outcome.error_message,
        duration_ms=duration_ms,
    )
    _emit_job_event(
        redis_mgr,
        user_id=user_id,
        event_name="platform.failed",
        post_id=post_id,
        job_id=job_id,
        platform=platform,
        status=PublishJobStatus.FAILED.value,
        error_code=outcome.error_code,
        error_message=outcome.error_message,
    )
    _finalize_post_if_operation_complete(
        db, redis_mgr, user_id=user_id, post_id=post_id, operation_id=operation_id
    )
    return {"job_id": job_id, "status": "failed"}


@celery_app.task(
    name="app.workers.publish_tasks.execute_publish_job",
    bind=True,
    max_retries=5,
    acks_late=True,
)
def execute_publish_job(self, job_id: str) -> dict[str, Any]:
    """Execute one social destination publish job with atomic lease, rate limits, and retries."""
    settings = get_settings()
    db = get_db_manager().get_sync_db()
    redis_mgr = get_redis_manager()
    storage = R2StorageService(settings)
    token_service = TokenService(redis_mgr=redis_mgr, settings=settings)

    job_oid = to_object_id(job_id, field_name="job_id")
    now = utc_now()
    worker_id = f"{socket.gethostname()}:{getattr(self.request, 'id', 'eager')}"
    lease_expires = now + timedelta(seconds=360)

    # Atomic claim (prevents duplicate execution across workers)
    job = db[Collections.PUBLISH_JOBS].find_one_and_update(
        {
            "_id": job_oid,
            "status": {
                "$in": [
                    PublishJobStatus.PENDING,
                    PublishJobStatus.QUEUED,
                    PublishJobStatus.RETRYING,
                ]
            },
            "$or": [{"lease_expires_at": None}, {"lease_expires_at": {"$lt": now}}],
        },
        {
            "$set": {
                "status": PublishJobStatus.PROCESSING,
                "worker_id": worker_id,
                "lease_expires_at": lease_expires,
                "started_at": now,
                "updated_at": now,
            },
            "$inc": {"attempt_count": 1},
        },
        return_document=ReturnDocument.AFTER,
    )

    if job is None:
        return {"job_id": job_id, "skipped": True, "reason": "already_claimed_or_terminal"}

    user_id = job["user_id"]
    post_id = job["post_id"]
    operation_id = job["operation_id"]
    attempt_num = int(job["attempt_count"])
    platform = SocialPlatform(job["platform"])
    caps = PLATFORM_CAPABILITIES[platform]

    def _mark_retry_exhausted_failed(*, err_code: str, err_msg: str) -> dict[str, Any]:
        fail_now = utc_now()
        db[Collections.PUBLISH_JOBS].update_one(
            {"_id": job_oid},
            {
                "$set": {
                    "status": PublishJobStatus.FAILED,
                    "lease_expires_at": None,
                    "error_code": err_code,
                    "error_message": err_msg[:300],
                    "completed_at": fail_now,
                    "updated_at": fail_now,
                }
            },
        )
        _record_attempt(
            db,
            job=job,
            attempt_number=attempt_num,
            status=PublishJobStatus.FAILED,
            started_at=now,
            error_code=err_code,
            error_message=err_msg[:300],
        )
        redis_mgr.publish_user_event_sync(
            str(user_id),
            "platform.failed",
            {
                "post_id": str(post_id),
                "job_id": job_id,
                "platform": platform.value,
                "error_code": err_code,
            },
        )
        _finalize_post_if_operation_complete(
            db, redis_mgr, user_id=user_id, post_id=post_id, operation_id=operation_id
        )
        return {"job_id": job_id, "status": "failed"}

    def _safe_retry_or_fail(
        *, countdown: int, err_code: str, err_msg: str, exc: Exception | None = None
    ) -> dict[str, Any]:
        # Dev thread fallback invokes .run() outside Celery (called_directly=True,
        # task_always_eager=False); return a bounded retrying signal instead of raising
        # an un-incremented Retry loop, and honor MongoDB max_attempts.
        if getattr(self.request, "called_directly", False) and not getattr(
            self.app.conf, "task_always_eager", False
        ):
            max_attempts = int(job.get("max_attempts", 3))
            if err_code != "PROVIDER_RATE_LIMITED" and attempt_num >= max_attempts:
                return _mark_retry_exhausted_failed(err_code=err_code, err_msg=err_msg)
            return {"job_id": job_id, "status": "retrying", "retry_after": countdown}
        try:
            if exc is not None:
                raise self.retry(exc=exc, countdown=countdown) from exc
            raise self.retry(countdown=countdown)
        except MaxRetriesExceededError:
            return _mark_retry_exhausted_failed(err_code=err_code, err_msg=err_msg)

    # Enforce per-provider and per-account rate limiting without consuming attempt_count
    allowed, _, retry_after = redis_mgr.check_sync_rate_limit(
        f"provider_acct:{platform.value}:{job['social_account_id']}",
        limit=caps.rate_limit_per_minute,
        window_seconds=60,
    )
    if not allowed:
        err_msg = f"Local rate limit exceeded for account; retrying in {retry_after}s."
        db[Collections.PUBLISH_JOBS].update_one(
            {"_id": job_oid},
            {
                "$set": {
                    "status": PublishJobStatus.RETRYING,
                    "lease_expires_at": None,
                    "error_code": "PROVIDER_RATE_LIMITED",
                    "error_message": err_msg,
                    "updated_at": utc_now(),
                },
                "$inc": {"attempt_count": -1},
            },
        )
        _record_attempt(
            db,
            job=job,
            attempt_number=attempt_num,
            status=PublishJobStatus.RETRYING,
            started_at=now,
            error_code="PROVIDER_RATE_LIMITED",
            error_message=err_msg,
        )
        logger.warning(
            "publish_rate_limited_retrying",
            job_id=job_id,
            post_id=str(post_id),
            platform=platform.value,
            attempt_number=attempt_num,
            retry_after=retry_after,
        )
        redis_mgr.publish_user_event_sync(
            str(user_id),
            "platform.retrying",
            {
                "post_id": str(post_id),
                "job_id": job_id,
                "platform": platform.value,
                "retry_after": retry_after,
            },
        )
        return _safe_retry_or_fail(
            countdown=max(2, retry_after),
            err_code="PROVIDER_RATE_LIMITED",
            err_msg=err_msg,
        )

    redis_mgr.publish_user_event_sync(
        str(user_id),
        "post.processing",
        {"post_id": str(post_id), "job_id": job_id, "platform": platform.value},
    )

    started_perf = time.perf_counter()
    started_at = utc_now()
    account = db[Collections.SOCIAL_ACCOUNTS].find_one(
        {"_id": job["social_account_id"], "user_id": user_id}
    )
    if account is None or account.get("status") != ConnectionStatus.CONNECTED:
        err_msg = "Social account is disconnected or invalid."
        db[Collections.PUBLISH_JOBS].update_one(
            {"_id": job_oid},
            {
                "$set": {
                    "status": PublishJobStatus.FAILED,
                    "lease_expires_at": None,
                    "error_code": "ACCOUNT_DISCONNECTED",
                    "error_message": err_msg,
                    "completed_at": utc_now(),
                    "updated_at": utc_now(),
                }
            },
        )
        _record_attempt(
            db,
            job=job,
            attempt_number=attempt_num,
            status=PublishJobStatus.FAILED,
            started_at=started_at,
            error_code="ACCOUNT_DISCONNECTED",
            error_message=err_msg,
        )
        _finalize_post_if_operation_complete(
            db, redis_mgr, user_id=user_id, post_id=post_id, operation_id=operation_id
        )
        return {"job_id": job_id, "status": "failed"}

    adapter = get_social_adapter(platform, settings=settings)

    try:
        access_token = token_service.get_valid_access_token_sync(
            db, user_id=user_id, account=account
        )
        snapshot = dict(job["snapshot"])
        if job.get("external_post_id") or job.get("creation_id"):
            logger.info(
                "publish_job_resuming_provider_verification",
                job_id=job_id,
                platform=platform.value,
                external_post_id=job.get("external_post_id"),
                creation_id=job.get("creation_id"),
            )
            outcome = adapter.verify_publish_status_sync(
                access_token=access_token,
                account=account,
                snapshot=snapshot,
                external_post_id=job.get("external_post_id"),
                creation_id=job.get("creation_id"),
            )
        else:
            media_objects = list(snapshot.get("media_objects", []))
            hydrated_media: list[dict[str, Any]] = []
            for m in media_objects:
                download_url = m.get("download_url")
                if not download_url and m.get("object_key") and storage.is_configured():
                    download_url = storage.create_presigned_get_url_sync(
                        object_key=m["object_key"], expires_in=900
                    )
                hydrated_media.append({**m, "download_url": download_url})

            if (
                not snapshot.get("cover_url")
                and snapshot.get("cover_media_id")
                and storage.is_configured()
            ):
                cover_oid = to_object_id(str(snapshot["cover_media_id"]), field_name="cover_media_id")
                cover_doc = db[Collections.MEDIA].find_one(
                    {"_id": cover_oid, "user_id": user_id, "status": "ready"}
                )
                if cover_doc:
                    needs_ig_cover_jpeg = (
                        job.get("platform") == "instagram"
                        and cover_doc.get("mime_type") != "image/jpeg"
                        and cover_doc.get("purpose") not in ("edited_variant", "reel_cover")
                        and bool(cover_doc.get("processed_key"))
                    )
                    c_key = (
                        cover_doc["processed_key"]
                        if needs_ig_cover_jpeg
                        else cover_doc.get("object_key") or cover_doc.get("processed_key")
                    )
                    if c_key:
                        cover_signed = storage.create_presigned_get_url_sync(
                            object_key=c_key, expires_in=900
                        )
                        snapshot["cover_url"] = cover_signed
                        snapshot["cover_download_url"] = cover_signed
                        snapshot["cover_mime_type"] = (
                            "image/jpeg"
                            if needs_ig_cover_jpeg
                            else cover_doc.get("mime_type", "image/jpeg")
                        )

            last_progress_pct = [-1]

            def _on_upload_progress(pct: int) -> None:
                clamped = max(0, min(100, pct))
                if clamped <= last_progress_pct[0]:
                    return
                if clamped < 100 and last_progress_pct[0] >= 0 and (clamped - last_progress_pct[0]) < 5:
                    return
                last_progress_pct[0] = clamped
                p_now = utc_now()
                p_msg = f"Uploading media to {caps.display_name} ({clamped}%)..."
                db[Collections.PUBLISH_JOBS].update_one(
                    {"_id": job_oid},
                    {
                        "$set": {
                            "status": PublishJobStatus.UPLOADING_MEDIA,
                            "upload_progress_pct": clamped,
                            "processing_stage": "uploading",
                            "status_message": p_msg,
                            "lease_expires_at": p_now + timedelta(seconds=360),
                            "updated_at": p_now,
                        }
                    },
                )
                _emit_job_event(
                    redis_mgr,
                    user_id=user_id,
                    event_name="media.upload_progress",
                    post_id=post_id,
                    job_id=job_id,
                    platform=platform,
                    status=PublishJobStatus.UPLOADING_MEDIA.value,
                    status_message=p_msg,
                    upload_progress_pct=clamped,
                )

            if hydrated_media:
                up_start = utc_now()
                db[Collections.PUBLISH_JOBS].update_one(
                    {"_id": job_oid},
                    {
                        "$set": {
                            "status": PublishJobStatus.UPLOADING_MEDIA,
                            "upload_started_at": job.get("upload_started_at") or up_start,
                            "processing_stage": "uploading",
                            "status_message": f"Uploading media to {caps.display_name}...",
                            "lease_expires_at": up_start + timedelta(seconds=600),
                            "updated_at": up_start,
                        }
                    },
                )
                _emit_job_event(
                    redis_mgr,
                    user_id=user_id,
                    event_name="media.uploading",
                    post_id=post_id,
                    job_id=job_id,
                    platform=platform,
                    status=PublishJobStatus.UPLOADING_MEDIA.value,
                    status_message=f"Uploading media to {caps.display_name}...",
                )
                up_sig = inspect.signature(adapter.upload_media_sync)
                if "progress_callback" in up_sig.parameters:
                    hydrated_media = cast(Any, adapter).upload_media_sync(
                        access_token=access_token,
                        account=account,
                        media_items=hydrated_media,
                        progress_callback=_on_upload_progress,
                    )
                else:
                    hydrated_media = adapter.upload_media_sync(
                        access_token=access_token,
                        account=account,
                        media_items=hydrated_media,
                    )

            pub_start = utc_now()
            pub_msg = (
                f"Uploading video to {caps.display_name}..."
                if platform == SocialPlatform.YOUTUBE
                else f"Publishing to {caps.display_name}..."
            )
            db[Collections.PUBLISH_JOBS].update_one(
                {"_id": job_oid},
                {
                    "$set": {
                        "status": (
                            PublishJobStatus.UPLOADING_MEDIA
                            if platform == SocialPlatform.YOUTUBE and hydrated_media
                            else PublishJobStatus.PUBLISHING
                        ),
                        "upload_started_at": job.get("upload_started_at") or pub_start,
                        "processing_stage": (
                            "uploading"
                            if platform == SocialPlatform.YOUTUBE and hydrated_media
                            else "publishing"
                        ),
                        "status_message": pub_msg,
                        "lease_expires_at": pub_start + timedelta(seconds=600),
                        "updated_at": pub_start,
                    }
                },
            )
            _emit_job_event(
                redis_mgr,
                user_id=user_id,
                event_name="platform.publishing",
                post_id=post_id,
                job_id=job_id,
                platform=platform,
                status=(
                    PublishJobStatus.UPLOADING_MEDIA.value
                    if platform == SocialPlatform.YOUTUBE and hydrated_media
                    else PublishJobStatus.PUBLISHING.value
                ),
                status_message=pub_msg,
            )

            pub_sig = inspect.signature(adapter.publish_post_sync)
            if "progress_callback" in pub_sig.parameters:
                outcome = cast(Any, adapter).publish_post_sync(
                    access_token=access_token,
                    account=account,
                    snapshot=snapshot,
                    uploaded_media=hydrated_media,
                    progress_callback=_on_upload_progress,
                )
            else:
                outcome = adapter.publish_post_sync(
                    access_token=access_token,
                    account=account,
                    snapshot=snapshot,
                    uploaded_media=hydrated_media,
                )
    except Exception as exc:
        duration_ms = int((time.perf_counter() - started_perf) * 1000)
        can_retry = attempt_num < int(job.get("max_attempts", 3))
        if can_retry:
            delay = min(300, int((2**attempt_num) * 5 + secrets.randbelow(3000) / 1000.0))
            db[Collections.PUBLISH_JOBS].update_one(
                {"_id": job_oid},
                {
                    "$set": {
                        "status": PublishJobStatus.RETRYING,
                        "lease_expires_at": None,
                        "error_code": "WORKER_EXCEPTION",
                        "error_message": str(exc)[:300],
                        "updated_at": utc_now(),
                    }
                },
            )
            _record_attempt(
                db,
                job=job,
                attempt_number=attempt_num,
                status=PublishJobStatus.RETRYING,
                started_at=started_at,
                error_code="WORKER_EXCEPTION",
                error_message=str(exc)[:300],
                duration_ms=duration_ms,
            )
            logger.warning(
                "publish_worker_exception_retrying",
                job_id=job_id,
                post_id=str(post_id),
                platform=platform.value,
                attempt_number=attempt_num,
                retry_delay=delay,
                error=str(exc)[:300],
            )
            redis_mgr.publish_user_event_sync(
                str(user_id),
                "platform.retrying",
                {"post_id": str(post_id), "job_id": job_id, "platform": platform.value},
            )
            return _safe_retry_or_fail(
                countdown=delay,
                err_code="WORKER_EXCEPTION",
                err_msg=str(exc)[:300],
                exc=exc,
            )

        logger.error(
            "publish_worker_exception_failed",
            job_id=job_id,
            post_id=str(post_id),
            platform=platform.value,
            attempt_number=attempt_num,
            error=str(exc)[:300],
        )

        db[Collections.PUBLISH_JOBS].update_one(
            {"_id": job_oid},
            {
                "$set": {
                    "status": PublishJobStatus.FAILED,
                    "lease_expires_at": None,
                    "error_code": "WORKER_EXCEPTION",
                    "error_message": str(exc)[:300],
                    "completed_at": utc_now(),
                    "updated_at": utc_now(),
                }
            },
        )
        _record_attempt(
            db,
            job=job,
            attempt_number=attempt_num,
            status=PublishJobStatus.FAILED,
            started_at=started_at,
            error_code="WORKER_EXCEPTION",
            error_message=str(exc)[:300],
            duration_ms=duration_ms,
        )
        redis_mgr.publish_user_event_sync(
            str(user_id),
            "platform.failed",
            {"post_id": str(post_id), "job_id": job_id, "platform": platform.value},
        )
        _finalize_post_if_operation_complete(
            db, redis_mgr, user_id=user_id, post_id=post_id, operation_id=operation_id
        )
        return {"job_id": job_id, "status": "failed"}

    duration_ms = int((time.perf_counter() - started_perf) * 1000)
    return _apply_terminal_or_processing_outcome(
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
        adapter=adapter,
        job=job,
        job_id=job_id,
        user_id=user_id,
        post_id=post_id,
        operation_id=operation_id,
        platform=platform,
        attempt_num=attempt_num,
        started_at=started_at,
        duration_ms=duration_ms,
        outcome=outcome,
        called_directly=bool(getattr(self.request, "called_directly", False)),
        task_always_eager=bool(getattr(self.app.conf, "task_always_eager", False)),
        retry_fn=_safe_retry_or_fail,
    )


@celery_app.task(
    name="app.workers.publish_tasks.verify_publish_job_status",
    bind=True,
    max_retries=0,
    acks_late=True,
)
def verify_publish_job_status(self, job_id: str) -> dict[str, Any]:
    """Poll provider processing & visibility state asynchronously without ever re-uploading."""
    settings = get_settings()
    db = get_db_manager().get_sync_db()
    redis_mgr = get_redis_manager()
    token_service = TokenService(redis_mgr=redis_mgr, settings=settings)

    job_oid = to_object_id(job_id, field_name="job_id")
    now = utc_now()
    worker_id = f"{socket.gethostname()}:{getattr(self.request, 'id', 'verify')}"
    job = db[Collections.PUBLISH_JOBS].find_one_and_update(
        {
            "_id": job_oid,
            "status": PublishJobStatus.PROCESSING,
            "$or": [
                {"external_post_id": {"$ne": None}},
                {"creation_id": {"$ne": None}},
            ],
            "$and": [
                {"$or": [{"lease_expires_at": None}, {"lease_expires_at": {"$lt": now}}]}
            ],
        },
        {
            "$set": {
                "worker_id": worker_id,
                "lease_expires_at": now + timedelta(seconds=120),
                "updated_at": now,
            },
            "$inc": {"verify_attempts": 1},
        },
        return_document=ReturnDocument.AFTER,
    )
    if job is None:
        return {"job_id": job_id, "skipped": True, "reason": "not_processing_or_leased"}

    user_id = job["user_id"]
    post_id = job["post_id"]
    operation_id = job["operation_id"]
    platform = SocialPlatform(job["platform"])
    attempt_num = max(1, int(job.get("attempt_count") or 1))
    started_at = job.get("started_at") or now

    account = db[Collections.SOCIAL_ACCOUNTS].find_one(
        {"_id": job["social_account_id"], "user_id": user_id}
    )
    if account is None or account.get("status") != ConnectionStatus.CONNECTED:
        db[Collections.PUBLISH_JOBS].update_one(
            {"_id": job_oid},
            {
                "$set": {
                    "status": PublishJobStatus.FAILED,
                    "lease_expires_at": None,
                    "next_verify_at": None,
                    "error_code": "ACCOUNT_DISCONNECTED",
                    "error_message": "Account disconnected while verifying provider processing status.",
                    "completed_at": utc_now(),
                    "updated_at": utc_now(),
                }
            },
        )
        _finalize_post_if_operation_complete(
            db, redis_mgr, user_id=user_id, post_id=post_id, operation_id=operation_id
        )
        return {"job_id": job_id, "status": "failed"}

    adapter = get_social_adapter(platform, settings=settings)
    started_perf = time.perf_counter()
    try:
        access_token = token_service.get_valid_access_token_sync(
            db, user_id=user_id, account=account
        )
        outcome = adapter.verify_publish_status_sync(
            access_token=access_token,
            account=account,
            snapshot=dict(job.get("snapshot") or {}),
            external_post_id=job.get("external_post_id"),
            creation_id=job.get("creation_id"),
        )
    except Exception as exc:
        delay = _verify_backoff_seconds(int(job.get("verify_attempts") or 1))
        err_now = utc_now()
        if int(job.get("verify_attempts") or 1) >= _MAX_VERIFY_ATTEMPTS:
            db[Collections.PUBLISH_JOBS].update_one(
                {"_id": job_oid},
                {
                    "$set": {
                        "status": PublishJobStatus.UNKNOWN,
                        "lease_expires_at": None,
                        "next_verify_at": None,
                        "error_code": "PROCESSING_VERIFICATION_ERROR",
                        "error_message": str(exc)[:300],
                        "completed_at": err_now,
                        "updated_at": err_now,
                    }
                },
            )
            _finalize_post_if_operation_complete(
                db, redis_mgr, user_id=user_id, post_id=post_id, operation_id=operation_id
            )
            return {"job_id": job_id, "status": "unknown"}

        db[Collections.PUBLISH_JOBS].update_one(
            {"_id": job_oid},
            {
                "$set": {
                    "lease_expires_at": None,
                    "next_verify_at": err_now + timedelta(seconds=delay),
                    "updated_at": err_now,
                }
            },
        )
        if not getattr(self.request, "called_directly", False) and not getattr(
            self.app.conf, "task_always_eager", False
        ):
            verify_publish_job_status.apply_async(args=[job_id], countdown=delay)
        return {"job_id": job_id, "status": "processing", "verify_after": delay}

    duration_ms = int((time.perf_counter() - started_perf) * 1000)
    return _apply_terminal_or_processing_outcome(
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
        adapter=adapter,
        job=job,
        job_id=job_id,
        user_id=user_id,
        post_id=post_id,
        operation_id=operation_id,
        platform=platform,
        attempt_num=attempt_num,
        started_at=started_at,
        duration_ms=duration_ms,
        outcome=outcome,
        called_directly=bool(getattr(self.request, "called_directly", False)),
        task_always_eager=bool(getattr(self.app.conf, "task_always_eager", False)),
        retry_fn=None,
    )
