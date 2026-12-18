import asyncio
import inspect
import uuid
from datetime import timedelta
from typing import Any

from pymongo import ReturnDocument

from app.core.config import get_settings
from app.core.database import Collections, get_db_manager
from app.core.logging import get_logger
from app.core.redis import get_redis_manager
from app.enums.notification import NotificationChannel, NotificationType
from app.enums.post import (
    AnalyticsSyncStatus,
    OutboxStatus,
    PostStatus,
    PublicationStatus,
    PublishJobStatus,
    ScheduledPostStatus,
)
from app.enums.social import ConnectionStatus, SocialPlatform
from app.integrations.instagram.adapter import InstagramAdapter
from app.integrations.registry import get_social_adapter
from app.services.analytics_service import (
    _has_meaningful_cached_data,
    analytics_outcome_to_fields,
    resolve_publication_content_type,
)
from app.services.preview_service import PreviewService
from app.services.publish_service import build_snapshot_for_variant
from app.services.token_service import TokenService
from app.utils.time import utc_now
from app.workers.celery_app import celery_app
from app.workers.publish_tasks import _finalize_post_if_operation_complete

logger = get_logger(__name__)


@celery_app.task(name="app.workers.scheduled_tasks.process_due_scheduled_posts")
def process_due_scheduled_posts() -> dict[str, Any]:
    """Atomically claim due scheduled posts and enqueue their publishing jobs."""
    settings = get_settings()
    db = get_db_manager().get_sync_db()
    redis_mgr = get_redis_manager()

    with redis_mgr.sync_distributed_lock("scheduler:due_posts", ttl_seconds=45) as (acquired, _):
        if not acquired:
            return {"claimed": 0, "skipped": "lock_held"}

        triggered = 0
        failed = 0
        now = utc_now()

        for _ in range(50):
            sched = db[Collections.SCHEDULED_POSTS].find_one_and_update(
                {
                    "status": ScheduledPostStatus.SCHEDULED,
                    "scheduled_at_utc": {"$lte": now},
                },
                {
                    "$set": {
                        "status": ScheduledPostStatus.CLAIMING,
                        "claimed_at": now,
                        "updated_at": now,
                    }
                },
                sort=[("scheduled_at_utc", 1)],
                return_document=ReturnDocument.AFTER,
            )
            if sched is None:
                break

            user_id = sched["user_id"]
            post_id = sched["post_id"]
            post = db[Collections.POSTS].find_one({"_id": post_id, "user_id": user_id})
            if post is None or post.get("status") != PostStatus.SCHEDULED:
                db[Collections.SCHEDULED_POSTS].update_one(
                    {"_id": sched["_id"]},
                    {
                        "$set": {
                            "status": ScheduledPostStatus.CANCELLED,
                            "last_error": "Post not found or no longer in scheduled state.",
                            "updated_at": utc_now(),
                        }
                    },
                )
                continue

            variants = list(
                db[Collections.POST_VARIANTS].find(
                    {"user_id": user_id, "post_id": post_id, "enabled": True}
                )
            )
            accounts = list(
                db[Collections.SOCIAL_ACCOUNTS].find(
                    {
                        "_id": {"$in": [v["social_account_id"] for v in variants]},
                        "user_id": user_id,
                        "status": ConnectionStatus.CONNECTED,
                    }
                )
            )
            acct_map = {str(a["_id"]): a for a in accounts}
            media_ids = list({mid for v in variants for mid in v.get("media_ids", [])})
            media_docs = (
                list(
                    db[Collections.MEDIA].find(
                        {"_id": {"$in": media_ids}, "user_id": user_id, "status": "ready"}
                    )
                )
                if media_ids
                else []
            )
            media_map = {str(m["_id"]): m for m in media_docs}

            eligible_variants = [v for v in variants if str(v["social_account_id"]) in acct_map]
            preview_svc = PreviewService()
            validated_variants: list[dict[str, Any]] = []
            validation_errors: list[str] = []
            for v in eligible_variants:
                acct = acct_map[str(v["social_account_id"])]
                v_media = [
                    media_map[str(mid)]
                    for mid in v.get("media_ids", [])
                    if str(mid) in media_map
                ]
                is_valid, errs, _ = preview_svc.validate_variant(
                    variant=v, account=acct, media_items=v_media
                )
                if is_valid:
                    validated_variants.append(v)
                else:
                    validation_errors.extend(errs)
            eligible_variants = validated_variants

            if not eligible_variants:
                err_msg = (
                    "; ".join(validation_errors[:3])
                    if validation_errors
                    else "No valid connected accounts remain at scheduled execution time."
                )
                fail_now = utc_now()
                db[Collections.SCHEDULED_POSTS].update_one(
                    {"_id": sched["_id"]},
                    {
                        "$set": {
                            "status": ScheduledPostStatus.FAILED,
                            "last_error": err_msg[:400],
                            "updated_at": fail_now,
                        }
                    },
                )
                db[Collections.POSTS].update_one(
                    {"_id": post_id},
                    {"$set": {"status": PostStatus.FAILED, "updated_at": fail_now}},
                )
                db[Collections.NOTIFICATIONS].insert_one(
                    {
                        "user_id": user_id,
                        "type": NotificationType.PUBLISH_FAILURE,
                        "channel": NotificationChannel.IN_APP,
                        "title": "Scheduled post failed validation",
                        "message": err_msg[:400],
                        "is_read": False,
                        "read_at": None,
                        "metadata": {"post_id": str(post_id)},
                        "created_at": fail_now,
                        "updated_at": fail_now,
                    }
                )
                redis_mgr.publish_user_event_sync(
                    str(user_id),
                    "post.completed",
                    {"post_id": str(post_id), "post_status": PostStatus.FAILED.value},
                )
                failed += 1
                continue

            operation_id = uuid.uuid4().hex
            exec_now = utc_now()
            db[Collections.POSTS].update_one(
                {"_id": post_id},
                {
                    "$set": {
                        "status": PostStatus.PUBLISHING,
                        "latest_operation_id": operation_id,
                        "updated_at": exec_now,
                    }
                },
            )
            db[Collections.SCHEDULED_POSTS].update_one(
                {"_id": sched["_id"]},
                {
                    "$set": {
                        "status": ScheduledPostStatus.TRIGGERED,
                        "operation_id": operation_id,
                        "triggered_at": exec_now,
                        "updated_at": exec_now,
                    }
                },
            )

            outbox_to_dispatch: list[tuple[Any, str]] = []
            for variant in eligible_variants:
                acct = acct_map[str(variant["social_account_id"])]
                v_media = [
                    media_map[str(mid)]
                    for mid in variant.get("media_ids", [])
                    if str(mid) in media_map
                ]
                snapshot = build_snapshot_for_variant(
                    variant=variant, account=acct, media_items=v_media
                )
                job_res = db[Collections.PUBLISH_JOBS].insert_one(
                    {
                        "user_id": user_id,
                        "post_id": post_id,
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
                        "snapshot": snapshot,
                        "status": PublishJobStatus.QUEUED,
                        "attempt_count": 0,
                        "max_attempts": 3,
                        "worker_id": None,
                        "lease_expires_at": None,
                        "scheduled_for": sched["scheduled_at_utc"],
                        "requested_at": exec_now,
                        "processing_stage": "queued",
                        "status_message": "Scheduled time reached; queued for publishing...",
                        "verify_attempts": 0,
                        "created_at": exec_now,
                        "updated_at": exec_now,
                    }
                )
                outbox_res = db[Collections.JOB_OUTBOX].insert_one(
                    {
                        "job_id": job_res.inserted_id,
                        "user_id": user_id,
                        "post_id": post_id,
                        "task_name": "app.workers.publish_tasks.execute_publish_job",
                        "queue_name": "publishing",
                        "payload": {"job_id": str(job_res.inserted_id)},
                        "status": OutboxStatus.PENDING,
                        "attempts": 0,
                        "next_attempt_at": exec_now,
                        "created_at": exec_now,
                        "updated_at": exec_now,
                    }
                )
                outbox_to_dispatch.append((outbox_res.inserted_id, str(job_res.inserted_id)))

            from app.workers.publish_tasks import execute_publish_job

            for outbox_id, job_id_str in outbox_to_dispatch:
                _dispatch_or_run_publish_task(execute_publish_job, job_id_str, redis_mgr, settings)
                db[Collections.JOB_OUTBOX].update_one(
                    {"_id": outbox_id},
                    {"$set": {"status": OutboxStatus.DISPATCHED, "dispatched_at": exec_now, "updated_at": exec_now}},
                )
            triggered += 1

        if triggered or failed:
            logger.info("scheduled_posts_processed", triggered=triggered, failed=failed)
        return {"triggered": triggered, "failed": failed}


def _dispatch_or_run_publish_task(task_obj: Any, job_id_str: str, redis_mgr: Any, settings: Any) -> None:
    """Dispatch Celery publish/verify task when worker is live, or execute concurrently in dev thread."""
    if not settings.is_test and not settings.CELERY_TASK_ALWAYS_EAGER:
        try:
            hb = redis_mgr.get_sync_client().get("worker:celery:heartbeat")
            if hb or celery_app.control.ping(timeout=0.35):
                task_obj.delay(job_id_str)
                return
        except Exception as exc:
            logger.debug("celery_ping_unavailable", error=str(exc)[:120])
    if settings.is_development and not settings.is_test and not settings.CELERY_TASK_ALWAYS_EAGER:
        import threading

        threading.Thread(target=task_obj.run, args=(job_id_str,), daemon=True).start()
        return
    task_obj.delay(job_id_str)


@celery_app.task(name="app.workers.scheduled_tasks.verify_processing_publications")
def verify_processing_publications() -> dict[str, Any]:
    """Poll due PROCESSING jobs that already have provider media/container IDs."""
    settings = get_settings()
    db = get_db_manager().get_sync_db()
    redis_mgr = get_redis_manager()
    now = utc_now()

    due_jobs = list(
        db[Collections.PUBLISH_JOBS]
        .find(
            {
                "status": PublishJobStatus.PROCESSING,
                "$or": [
                    {"external_post_id": {"$ne": None}},
                    {"creation_id": {"$ne": None}},
                ],
                "$and": [
                    {"$or": [{"next_verify_at": None}, {"next_verify_at": {"$lte": now}}]},
                    {"$or": [{"lease_expires_at": None}, {"lease_expires_at": {"$lt": now}}]},
                ],
            }
        )
        .limit(40)
    )
    if not due_jobs:
        return {"verified_dispatched": 0}

    from app.workers.publish_tasks import verify_publish_job_status

    count = 0
    for job in due_jobs:
        _dispatch_or_run_publish_task(verify_publish_job_status, str(job["_id"]), redis_mgr, settings)
        count += 1
    return {"verified_dispatched": count}


@celery_app.task(name="app.workers.scheduled_tasks.reconcile_outbox_and_stale_jobs")
def reconcile_outbox_and_stale_jobs() -> dict[str, Any]:
    """Recover pending outbox dispatches, orphaned queued jobs, and crashed worker leases safely."""
    settings = get_settings()
    db = get_db_manager().get_sync_db()
    redis_mgr = get_redis_manager()
    now = utc_now()

    # Record scheduler heartbeat for admin diagnostics
    redis_mgr.get_sync_client().set("worker:scheduler:heartbeat", now.isoformat(), ex=120)

    from app.workers.publish_tasks import execute_publish_job, verify_publish_job_status

    dispatched = 0
    pending_outbox = list(
        db[Collections.JOB_OUTBOX]
        .find({"status": OutboxStatus.PENDING, "next_attempt_at": {"$lte": now}})
        .limit(100)
    )
    for entry in pending_outbox:
        _dispatch_or_run_publish_task(execute_publish_job, str(entry["job_id"]), redis_mgr, settings)
        db[Collections.JOB_OUTBOX].update_one(
            {"_id": entry["_id"]},
            {"$set": {"status": OutboxStatus.DISPATCHED, "dispatched_at": now, "updated_at": now}},
        )
        dispatched += 1

    # Recover orphaned QUEUED jobs whose outbox dispatch failed or got dropped after restart
    orphaned_queued = list(
        db[Collections.PUBLISH_JOBS]
        .find(
            {
                "status": {"$in": [PublishJobStatus.QUEUED, PublishJobStatus.RETRYING]},
                "lease_expires_at": None,
                "updated_at": {"$lt": now - timedelta(seconds=20)},
            }
        )
        .limit(50)
    )
    for q_job in orphaned_queued:
        _dispatch_or_run_publish_task(execute_publish_job, str(q_job["_id"]), redis_mgr, settings)
        dispatched += 1

    # 1. Pre-publish crashed leases (PROCESSING without provider ID / UPLOADING_MEDIA): safe to retry or verify!
    recovered_pre = 0
    stale_pre_jobs = list(
        db[Collections.PUBLISH_JOBS]
        .find(
            {
                "status": {"$in": [PublishJobStatus.PROCESSING, PublishJobStatus.UPLOADING_MEDIA]},
                "lease_expires_at": {"$lt": now},
            }
        )
        .limit(50)
    )
    for job in stale_pre_jobs:
        has_provider_id = bool(job.get("external_post_id") or job.get("creation_id"))
        if has_provider_id:
            res = db[Collections.PUBLISH_JOBS].update_one(
                {
                    "_id": job["_id"],
                    "status": {"$in": [PublishJobStatus.PROCESSING, PublishJobStatus.UPLOADING_MEDIA]},
                    "lease_expires_at": {"$lt": now},
                },
                {
                    "$set": {
                        "status": PublishJobStatus.PROCESSING,
                        "lease_expires_at": None,
                        "next_verify_at": now,
                        "updated_at": now,
                    }
                },
            )
            if res.modified_count == 1:
                _dispatch_or_run_publish_task(
                    verify_publish_job_status, str(job["_id"]), redis_mgr, settings
                )
                recovered_pre += 1
        else:
            res = db[Collections.PUBLISH_JOBS].update_one(
                {
                    "_id": job["_id"],
                    "status": {"$in": [PublishJobStatus.PROCESSING, PublishJobStatus.UPLOADING_MEDIA]},
                    "lease_expires_at": {"$lt": now},
                },
                {
                    "$set": {
                        "status": PublishJobStatus.RETRYING,
                        "lease_expires_at": None,
                        "error_code": "WORKER_LEASE_EXPIRED",
                        "error_message": "Worker lease expired prior to publish call; re-queued safely.",
                        "updated_at": now,
                    }
                },
            )
            if res.modified_count == 1:
                _dispatch_or_run_publish_task(
                    execute_publish_job, str(job["_id"]), redis_mgr, settings
                )
                recovered_pre += 1

    # 2. Recover stuck CLAIMING schedules older than 5 minutes
    db[Collections.SCHEDULED_POSTS].update_many(
        {
            "status": ScheduledPostStatus.CLAIMING,
            "claimed_at": {"$lt": now - timedelta(minutes=5)},
        },
        {
            "$set": {
                "status": ScheduledPostStatus.SCHEDULED,
                "claimed_at": None,
                "updated_at": now,
            }
        },
    )

    # 3. Mid-publish crashed leases (PUBLISHING): reconcile if external_post_id exists, else UNKNOWN!
    marked_unknown = 0
    stale_pub_jobs = list(
        db[Collections.PUBLISH_JOBS]
        .find(
            {
                "status": PublishJobStatus.PUBLISHING,
                "lease_expires_at": {"$lt": now},
            }
        )
        .limit(50)
    )
    settings = get_settings()
    token_svc = TokenService(redis_mgr=redis_mgr, settings=settings)
    for job in stale_pub_jobs:
        reconciled_terminal = False
        ext_id = job.get("external_post_id")
        c_id = job.get("creation_id")
        if ext_id or c_id:
            try:
                acct = db[Collections.SOCIAL_ACCOUNTS].find_one(
                    {"_id": job["social_account_id"], "user_id": job["user_id"]}
                )
                if acct is not None:
                    tok = token_svc.get_valid_access_token_sync(
                        db, user_id=job["user_id"], account=acct
                    )
                    adapter = get_social_adapter(job["platform"], settings=settings)
                    verify_out = adapter.verify_publish_status_sync(
                        access_token=tok,
                        account=acct,
                        snapshot=dict(job.get("snapshot") or {}),
                        external_post_id=str(ext_id) if ext_id else None,
                        creation_id=str(c_id) if c_id else None,
                    )
                    if verify_out.success and not verify_out.processing_pending:
                        db[Collections.PUBLISH_JOBS].update_one(
                            {"_id": job["_id"], "status": PublishJobStatus.PUBLISHING},
                            {
                                "$set": {
                                    "status": PublishJobStatus.PUBLISHED,
                                    "lease_expires_at": None,
                                    "external_post_id": verify_out.external_post_id or ext_id,
                                    "external_post_url": verify_out.external_post_url
                                    or job.get("external_post_url"),
                                    "status_message": verify_out.status_message,
                                    "published_at": now,
                                    "completed_at": now,
                                    "updated_at": now,
                                }
                            },
                        )
                        reconciled_terminal = True
                    elif verify_out.success and verify_out.processing_pending:
                        db[Collections.PUBLISH_JOBS].update_one(
                            {"_id": job["_id"], "status": PublishJobStatus.PUBLISHING},
                            {
                                "$set": {
                                    "status": PublishJobStatus.PROCESSING,
                                    "lease_expires_at": None,
                                    "external_post_id": verify_out.external_post_id or ext_id,
                                    "external_post_url": verify_out.external_post_url
                                    or job.get("external_post_url"),
                                    "status_message": verify_out.status_message,
                                    "next_verify_at": now + timedelta(seconds=5),
                                    "updated_at": now,
                                }
                            },
                        )
                        _dispatch_or_run_publish_task(
                            verify_publish_job_status, str(job["_id"]), redis_mgr, settings
                        )
                        recovered_pre += 1
                        continue
            except Exception as exc:
                logger.warning("stale_job_reconcile_check_failed", job_id=str(job["_id"]), error=str(exc))

        if reconciled_terminal:
            _finalize_post_if_operation_complete(
                db,
                redis_mgr,
                user_id=job["user_id"],
                post_id=job["post_id"],
                operation_id=job["operation_id"],
            )
            continue

        res = db[Collections.PUBLISH_JOBS].update_one(
            {
                "_id": job["_id"],
                "status": PublishJobStatus.PUBLISHING,
                "lease_expires_at": {"$lt": now},
            },
            {
                "$set": {
                    "status": PublishJobStatus.UNKNOWN,
                    "lease_expires_at": None,
                    "error_code": "WORKER_CRASHED_DURING_PUBLISH",
                    "error_message": "Worker crashed during external publish request; manual verification required.",
                    "completed_at": now,
                    "updated_at": now,
                }
            },
        )
        if res.modified_count == 1:
            marked_unknown += 1
            _finalize_post_if_operation_complete(
                db,
                redis_mgr,
                user_id=job["user_id"],
                post_id=job["post_id"],
                operation_id=job["operation_id"],
            )

    return {
        "outbox_dispatched": dispatched,
        "recovered_pre_publish": recovered_pre,
        "marked_unknown": marked_unknown,
    }


def _sync_single_job_metrics_sync(
    db: Any,
    redis_mgr: Any,
    settings: Any,
    token_service: TokenService,
    *,
    job: dict[str, Any],
    account: dict[str, Any],
    cached_demographics: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    ext_id = job.get("external_post_id")
    if not ext_id:
        return False, cached_demographics

    snap = job.get("snapshot") or {}
    pub_ts = job.get("completed_at") or job.get("started_at") or job["created_at"]
    access_token = token_service.get_valid_access_token_sync(
        db, user_id=job["user_id"], account=account
    )

    if job["platform"] == SocialPlatform.INSTAGRAM.value:
        outcome = asyncio.run(
            InstagramAdapter(settings).fetch_detailed_media_insights(
                access_token=access_token,
                account=account,
                external_post_id=str(ext_id),
                post_format=snap.get("post_format"),
                published_at=pub_ts,
                include_audience=cached_demographics is None,
            )
        )
        if outcome.audience_demographics is None and cached_demographics is not None:
            outcome.audience_demographics = cached_demographics
        elif outcome.audience_demographics is not None:
            cached_demographics = outcome.audience_demographics
    else:
        adapter = get_social_adapter(job["platform"], settings=settings)
        sig = inspect.signature(adapter.fetch_analytics)
        pre_ct = resolve_publication_content_type(
            platform=job["platform"],
            post_format=snap.get("post_format"),
            content_type=job.get("content_type") or snap.get("content_type"),
            media_objects=snap.get("media_objects") or [],
        )
        kw: dict[str, Any] = {
            "access_token": access_token,
            "account": account,
            "external_post_id": str(ext_id),
        }
        if "post_format" in sig.parameters:
            kw["post_format"] = snap.get("post_format")
        if "content_type" in sig.parameters:
            kw["content_type"] = pre_ct
        if "provider_ids" in sig.parameters:
            kw["provider_ids"] = job.get("provider_ids") or {}
        if "media_objects" in sig.parameters:
            kw["media_objects"] = snap.get("media_objects") or []
        if "published_at" in sig.parameters:
            kw["published_at"] = pub_ts
        outcome = asyncio.run(adapter.fetch_analytics(**kw))

    existing = db[Collections.ANALYTICS].find_one(
        {
            "user_id": job["user_id"],
            "social_account_id": account["_id"],
            "external_post_id": str(ext_id),
        }
    )
    now = utc_now()
    job_patch: dict[str, Any] = {"analytics_last_attempted_at": now, "updated_at": now}
    if outcome.provider_ids:
        merged_pids = {**(job.get("provider_ids") or {}), **outcome.provider_ids}
        if merged_pids != (job.get("provider_ids") or {}):
            job_patch["provider_ids"] = merged_pids
    if outcome.external_post_deleted:
        del_ts = job.get("deleted_at") or job.get("deleted_from_provider_at") or now
        job_patch.update(
            {
                "publication_status": PublicationStatus.DELETED_EXTERNALLY.value,
                "provider_status": PublicationStatus.DELETED_EXTERNALLY.value,
                "publication_status_checked_at": now,
                "publication_status_reason": outcome.unsupported_reason,
                "deleted_from_provider_at": del_ts,
                "deleted_at": del_ts,
                "deletion_source": "external",
            }
        )
    elif outcome.supported:
        job_patch.update(
            {
                "publication_status": PublicationStatus.PUBLISHED.value,
                "provider_status": PublicationStatus.PUBLISHED.value,
                "publication_status_checked_at": now,
                "publication_status_reason": None,
                "analytics_permission_status": "granted",
                "analytics_sync_status": (
                    AnalyticsSyncStatus.PROCESSING.value
                    if outcome.processing_delay_note and outcome.estimated_minutes_watched is None
                    else AnalyticsSyncStatus.SYNCED.value
                ),
                "analytics_last_synced_at": now,
            }
        )
    elif outcome.permission_required:
        job_patch["analytics_sync_status"] = AnalyticsSyncStatus.PERMISSION_REQUIRED.value
        job_patch["analytics_permission_status"] = "permission_required"
        if str(job.get("publication_status") or "") == PublicationStatus.PERMISSION_REQUIRED.value:
            job_patch["publication_status"] = PublicationStatus.PUBLISHED.value
    db[Collections.PUBLISH_JOBS].update_one({"_id": job["_id"]}, {"$set": job_patch})
    if outcome.verified_scopes:
        cleaned_scopes = list(
            dict.fromkeys(str(s).strip() for s in outcome.verified_scopes if str(s).strip())
        )
        if cleaned_scopes and cleaned_scopes != [str(s) for s in (account.get("scopes") or [])]:
            meta = dict(account.get("metadata") or {})
            meta["insights_permission_granted"] = any(
                s in cleaned_scopes
                for s in ("instagram_manage_insights", "instagram_business_manage_insights")
            )
            db[Collections.SOCIAL_ACCOUNTS].update_one(
                {"_id": account["_id"], "user_id": job["user_id"]},
                {
                    "$set": {
                        "scopes": cleaned_scopes,
                        "metadata": meta,
                        "last_validated_at": now,
                        "updated_at": now,
                    }
                },
            )
            db[Collections.OAUTH_CONNECTIONS].update_one(
                {"social_account_id": account["_id"], "user_id": job["user_id"], "revoked_at": None},
                {"$set": {"scopes": cleaned_scopes, "updated_at": now}},
            )

    content_type = resolve_publication_content_type(
        platform=job["platform"],
        post_format=snap.get("post_format"),
        content_type=job.get("content_type") or snap.get("content_type"),
        media_objects=snap.get("media_objects") or [],
        provider_media=outcome.provider_media,
    )

    prov_permalink = (outcome.provider_media or {}).get("permalink")
    if prov_permalink and not job.get("external_post_url"):
        db[Collections.PUBLISH_JOBS].update_one(
            {"_id": job["_id"]},
            {"$set": {"external_post_url": prov_permalink, "updated_at": now}},
        )

    if outcome.preserve_cached_on_failure and _has_meaningful_cached_data(existing):
        assert existing is not None
        patch_fields: dict[str, Any] = {
            "last_attempted_at": now,
            "last_sync_error": outcome.unsupported_reason,
            "data_freshness": (
                "expired_snapshot" if outcome.story_status == "expired" else "stale_cached"
            ),
            "updated_at": now,
        }
        if outcome.story_status:
            patch_fields["story_status"] = outcome.story_status
        db[Collections.ANALYTICS].update_one({"_id": existing["_id"]}, {"$set": patch_fields})
        return True, cached_demographics

    payload = analytics_outcome_to_fields(
        outcome,
        publication_id=job["_id"],
        post_format=snap.get("post_format"),
        content_type=content_type,
    )
    if outcome.story_status == "expired":
        payload["data_freshness"] = "expired_no_snapshot"
    elif not outcome.supported:
        payload["data_freshness"] = (
            "permission_required" if outcome.permission_required else "unavailable"
        )

    db[Collections.ANALYTICS].update_one(
        {
            "user_id": job["user_id"],
            "social_account_id": account["_id"],
            "external_post_id": str(ext_id),
        },
        {
            "$set": {
                "platform": job["platform"],
                "post_id": job["post_id"],
                **payload,
                "synced_at": now,
                "updated_at": now,
            },
            "$setOnInsert": {"created_at": now},
        },
        upsert=True,
    )

    if outcome.supported:
        snapshot_metrics = {
            "views": outcome.views,
            "reach": outcome.reach,
            "likes": outcome.likes,
            "comments": outcome.comments,
            "shares": outcome.shares,
            "saves": outcome.saves,
            "reposts": outcome.reposts,
            "total_interactions": outcome.total_interactions,
            "profile_visits": outcome.profile_visits,
            "follows": outcome.follows,
            "replies": outcome.replies,
            "exits": outcome.exits,
            "taps_forward": outcome.taps_forward,
            "taps_back": outcome.taps_back,
            "swipe_forward": outcome.swipe_forward,
            "avg_watch_time_ms": outcome.avg_watch_time_ms,
            "total_watch_time_ms": outcome.total_watch_time_ms,
        }
        latest_snap = db[Collections.ANALYTICS_SNAPSHOTS].find_one(
            {"user_id": job["user_id"], "publication_id": job["_id"]},
            sort=[("collected_at", -1)],
        )
        should_insert = True
        if latest_snap is not None:
            lm = latest_snap.get("metrics") or {}
            changed = any(lm.get(k) != snapshot_metrics.get(k) for k in snapshot_metrics)
            collected = latest_snap.get("collected_at")
            elapsed = (now - collected).total_seconds() if collected else 9999.0
            if not changed and elapsed < 900:
                should_insert = False
        if should_insert:
            db[Collections.ANALYTICS_SNAPSHOTS].insert_one(
                {
                    "user_id": job["user_id"],
                    "publication_id": job["_id"],
                    "post_id": job["post_id"],
                    "social_account_id": account["_id"],
                    "platform": job["platform"],
                    "external_post_id": str(ext_id),
                    "content_type": content_type,
                    "post_format": snap.get("post_format"),
                    "reporting_period": "lifetime",
                    "data_source": outcome.data_source,
                    "provider_api_version": outcome.provider_api_version,
                    "story_status": outcome.story_status,
                    "metrics": snapshot_metrics,
                    "metric_availability": outcome.metric_availability,
                    "collected_at": now,
                    "created_at": now,
                    "updated_at": now,
                }
            )
    return True, cached_demographics


@celery_app.task(name="app.workers.scheduled_tasks.sync_single_publication_analytics")
def sync_single_publication_analytics(job_id: str) -> dict[str, Any]:
    """Delayed initial / targeted analytics synchronization for a single publication."""
    settings = get_settings()
    if not settings.FEATURE_FLAGS.get("analytics_sync", True):
        return {"synced": False, "skipped": "feature_disabled"}

    db = get_db_manager().get_sync_db()
    redis_mgr = get_redis_manager()
    token_service = TokenService(redis_mgr=redis_mgr, settings=settings)

    from app.core.database import to_object_id

    oid = to_object_id(job_id, field_name="job_id")
    job = db[Collections.PUBLISH_JOBS].find_one(
        {"_id": oid, "status": PublishJobStatus.PUBLISHED, "external_post_id": {"$ne": None}}
    )
    if job is None:
        return {"synced": False, "reason": "not_found_or_unpublished"}

    account = db[Collections.SOCIAL_ACCOUNTS].find_one(
        {"_id": job["social_account_id"], "status": ConnectionStatus.CONNECTED}
    )
    if account is None:
        return {"synced": False, "reason": "account_disconnected"}

    try:
        ok, _ = _sync_single_job_metrics_sync(
            db, redis_mgr, settings, token_service, job=job, account=account
        )
        return {"synced": ok, "job_id": job_id}
    except Exception as exc:
        logger.warning("single_publication_analytics_failed", job_id=job_id, error=str(exc))
        return {"synced": False, "error": str(exc)[:200]}


@celery_app.task(name="app.workers.scheduled_tasks.sync_recent_analytics")
def sync_recent_analytics() -> dict[str, Any]:
    """Synchronize engagement metrics for recent Posts/Reels and active 24h Stories."""
    settings = get_settings()
    if not settings.FEATURE_FLAGS.get("analytics_sync", True):
        return {"synced": 0, "skipped": "feature_disabled"}

    db = get_db_manager().get_sync_db()
    redis_mgr = get_redis_manager()
    token_service = TokenService(redis_mgr=redis_mgr, settings=settings)

    with redis_mgr.sync_distributed_lock("analytics:sync_recent", ttl_seconds=240) as (acquired, _):
        if not acquired:
            return {"synced": 0, "skipped": "lock_held"}

        lookback_days = max(1, int(getattr(settings, "ANALYTICS_SYNC_LOOKBACK_DAYS", 30)))
        cutoff = utc_now() - timedelta(days=lookback_days)
        story_cutoff = utc_now() - timedelta(hours=26)

        # Active Stories first (< 26h window) so metrics are captured before 24h expiry
        story_jobs = list(
            db[Collections.PUBLISH_JOBS]
            .find(
                {
                    "status": PublishJobStatus.PUBLISHED,
                    "platform": SocialPlatform.INSTAGRAM.value,
                    "snapshot.post_format": "story",
                    "external_post_id": {"$ne": None},
                    "completed_at": {"$gte": story_cutoff},
                }
            )
            .sort("completed_at", -1)
            .limit(40)
        )
        recent_jobs = list(
            db[Collections.PUBLISH_JOBS]
            .find(
                {
                    "status": PublishJobStatus.PUBLISHED,
                    "external_post_id": {"$ne": None},
                    "completed_at": {"$gte": cutoff},
                    "_id": {"$nin": [j["_id"] for j in story_jobs]},
                }
            )
            .sort("completed_at", -1)
            .limit(80)
        )

        synced = 0
        demographics_by_account: dict[str, dict[str, Any]] = {}
        for job in [*story_jobs, *recent_jobs]:
            account = db[Collections.SOCIAL_ACCOUNTS].find_one(
                {"_id": job["social_account_id"], "status": ConnectionStatus.CONNECTED}
            )
            if account is None:
                continue
            acct_key = str(account["_id"])
            try:
                ok, demo = _sync_single_job_metrics_sync(
                    db,
                    redis_mgr,
                    settings,
                    token_service,
                    job=job,
                    account=account,
                    cached_demographics=demographics_by_account.get(acct_key),
                )
                if demo is not None:
                    demographics_by_account[acct_key] = demo
                if ok:
                    synced += 1
            except Exception as exc:
                logger.warning("analytics_sync_item_failed", job_id=str(job["_id"]), error=str(exc))

        return {"synced": synced}


@celery_app.task(name="app.workers.scheduled_tasks.sync_publication_existence_statuses")
def sync_publication_existence_statuses() -> dict[str, Any]:
    """Background check verifying published destination posts still exist on providers without altering cached analytics."""
    settings = get_settings()
    db = get_db_manager().get_sync_db()
    redis_mgr = get_redis_manager()
    token_service = TokenService(redis_mgr=redis_mgr, settings=settings)

    with redis_mgr.sync_distributed_lock("publications:sync_existence", ttl_seconds=180) as (acquired, _):
        if not acquired:
            return {"checked": 0, "skipped": "lock_held"}

        now = utc_now()
        cutoff = now - timedelta(days=30)
        recheck_cutoff = now - timedelta(minutes=25)
        jobs = list(
            db[Collections.PUBLISH_JOBS]
            .find(
                {
                    "status": PublishJobStatus.PUBLISHED,
                    "external_post_id": {"$ne": None},
                    "hidden_from_history": {"$ne": True},
                    "publication_status": {
                        "$nin": [
                            PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value,
                            PublicationStatus.DELETED_EXTERNALLY.value,
                        ]
                    },
                    "completed_at": {"$gte": cutoff},
                    "$or": [
                        {"publication_status_checked_at": None},
                        {"publication_status_checked_at": {"$exists": False}},
                        {"publication_status_checked_at": {"$lte": recheck_cutoff}},
                    ],
                }
            )
            .sort("publication_status_checked_at", 1)
            .limit(40)
        )

        checked = 0
        deleted_detected = 0
        for job in jobs:
            ext_id = job.get("external_post_id")
            if not ext_id:
                continue
            account = db[Collections.SOCIAL_ACCOUNTS].find_one({"_id": job["social_account_id"]})
            if account is None or account.get("status") != ConnectionStatus.CONNECTED:
                db[Collections.PUBLISH_JOBS].update_one(
                    {"_id": job["_id"]},
                    {
                        "$set": {
                            "publication_status": PublicationStatus.ACCOUNT_DISCONNECTED.value,
                            "publication_status_checked_at": now,
                            "updated_at": now,
                        }
                    },
                )
                continue

            adapter = get_social_adapter(job["platform"], settings=settings)
            if not adapter.capabilities.supports_status_check:
                continue
            try:
                access_token = token_service.get_valid_access_token_sync(
                    db, user_id=job["user_id"], account=account
                )
                snap = job.get("snapshot") or {}
                st_sig = inspect.signature(adapter.fetch_post_status_sync)
                st_kwargs: dict[str, Any] = {
                    "access_token": access_token,
                    "account": account,
                    "external_post_id": str(ext_id),
                }
                if "provider_ids" in st_sig.parameters:
                    st_kwargs["provider_ids"] = job.get("provider_ids") or {}
                if "post_format" in st_sig.parameters:
                    st_kwargs["post_format"] = snap.get("post_format")
                if "content_type" in st_sig.parameters:
                    st_kwargs["content_type"] = resolve_publication_content_type(
                        platform=job["platform"],
                        post_format=snap.get("post_format"),
                        content_type=job.get("content_type") or snap.get("content_type"),
                        media_objects=snap.get("media_objects") or [],
                    )
                res = adapter.fetch_post_status_sync(**st_kwargs)
                checked += 1
                state = str(res.get("state") or "")
                exists = res.get("exists")
                existing_pub = str(
                    job.get("publication_status") or PublicationStatus.PUBLISHED.value
                )
                if existing_pub == PublicationStatus.PERMISSION_REQUIRED.value:
                    existing_pub = PublicationStatus.PUBLISHED.value

                if exists is True or state == "published":
                    pub_stat = PublicationStatus.PUBLISHED.value
                    prov_stat = PublicationStatus.PUBLISHED.value
                elif exists is False or state == "deleted_externally":
                    pub_stat = PublicationStatus.DELETED_EXTERNALLY.value
                    prov_stat = PublicationStatus.DELETED_EXTERNALLY.value
                    deleted_detected += 1
                elif state == "account_disconnected":
                    pub_stat = PublicationStatus.ACCOUNT_DISCONNECTED.value
                    prov_stat = PublicationStatus.ACCOUNT_DISCONNECTED.value
                elif state in ("status_unavailable", "permission_required", "unsupported"):
                    pub_stat = (
                        existing_pub
                        if existing_pub
                        in (
                            PublicationStatus.DELETED_EXTERNALLY.value,
                            PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value,
                        )
                        else PublicationStatus.PUBLISHED.value
                    )
                    prov_stat = PublicationStatus.STATUS_UNAVAILABLE.value
                elif state == "publication_inaccessible":
                    pub_stat = PublicationStatus.PUBLICATION_INACCESSIBLE.value
                    prov_stat = PublicationStatus.PUBLICATION_INACCESSIBLE.value
                else:
                    pub_stat = PublicationStatus.SYNCHRONIZATION_FAILED.value
                    prov_stat = PublicationStatus.SYNCHRONIZATION_FAILED.value

                patch: dict[str, Any] = {
                    "publication_status": pub_stat,
                    "provider_status": prov_stat,
                    "publication_status_checked_at": now,
                    "publication_status_reason": res.get("reason"),
                    "updated_at": now,
                }
                if pub_stat == PublicationStatus.DELETED_EXTERNALLY.value:
                    del_ts = job.get("deleted_at") or job.get("deleted_from_provider_at") or now
                    patch["deleted_from_provider_at"] = del_ts
                    patch["deleted_at"] = del_ts
                    patch["deletion_source"] = "external"
                db[Collections.PUBLISH_JOBS].update_one({"_id": job["_id"]}, {"$set": patch})
            except Exception as exc:
                logger.warning(
                    "publication_existence_check_failed",
                    job_id=str(job["_id"]),
                    error=str(exc)[:200],
                )

        return {"checked": checked, "deleted_detected": deleted_detected}
