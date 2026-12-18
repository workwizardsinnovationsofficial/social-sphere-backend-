from contextlib import suppress

from celery import Celery
from kombu import Exchange, Queue

from app.core.config import get_settings

settings = get_settings()

celery_app = Celery(
    "socialhub",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    include=[
        "app.workers.publish_tasks",
        "app.workers.email_tasks",
        "app.workers.media_tasks",
        "app.workers.token_tasks",
        "app.workers.scheduled_tasks",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_always_eager=settings.CELERY_TASK_ALWAYS_EAGER,
    task_eager_propagates=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
    result_expires=3600,
    task_default_queue="publishing",
    task_default_exchange="publishing",
    task_default_routing_key="publishing",
    task_queues=(
        Queue("publishing", Exchange("publishing", type="direct"), routing_key="publishing"),
        Queue("email", Exchange("email", type="direct"), routing_key="email"),
        Queue("media", Exchange("media", type="direct"), routing_key="media"),
        Queue("ai", Exchange("ai", type="direct"), routing_key="ai"),
        Queue("scheduler", Exchange("scheduler", type="direct"), routing_key="scheduler"),
    ),
    task_routes={
        "app.workers.publish_tasks.*": {"queue": "publishing"},
        "app.workers.email_tasks.*": {"queue": "email"},
        "app.workers.media_tasks.*": {"queue": "media"},
        "app.workers.token_tasks.*": {"queue": "scheduler"},
        "app.workers.scheduled_tasks.*": {"queue": "scheduler"},
    },
    beat_schedule={
        "process-due-scheduled-posts": {
            "task": "app.workers.scheduled_tasks.process_due_scheduled_posts",
            "schedule": 15.0,
        },
        "verify-processing-publications": {
            "task": "app.workers.scheduled_tasks.verify_processing_publications",
            "schedule": 10.0,
        },
        "reconcile-outbox-and-stale-jobs": {
            "task": "app.workers.scheduled_tasks.reconcile_outbox_and_stale_jobs",
            "schedule": 20.0,
        },
        "cleanup-orphaned-media": {
            "task": "app.workers.media_tasks.cleanup_orphaned_media",
            "schedule": 3600.0,
        },
        "check-expiring-social-tokens": {
            "task": "app.workers.token_tasks.check_expiring_social_tokens",
            "schedule": 21600.0,
        },
        "sync-recent-analytics": {
            "task": "app.workers.scheduled_tasks.sync_recent_analytics",
            "schedule": float(settings.ANALYTICS_SYNC_INTERVAL_SECONDS),
        },
        "sync-publication-existence-statuses": {
            "task": "app.workers.scheduled_tasks.sync_publication_existence_statuses",
            "schedule": 1800.0,
        },
    },
)


def _refresh_celery_worker_heartbeat(**_kwargs: object) -> None:
    if settings.is_test:
        return
    with suppress(Exception):
        from app.core.redis import get_redis_manager
        from app.utils.time import utc_now

        get_redis_manager().get_sync_client().set(
            "worker:celery:heartbeat", utc_now().isoformat(), ex=90
        )


with suppress(Exception):
    from celery.signals import task_prerun, worker_ready

    worker_ready.connect(_refresh_celery_worker_heartbeat, weak=False)
    task_prerun.connect(_refresh_celery_worker_heartbeat, weak=False)
