from datetime import datetime
from typing import Any, overload

from bson import ObjectId
from bson.errors import InvalidId
from pymongo import ASCENDING, DESCENDING, AsyncMongoClient, IndexModel, MongoClient
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.database import Database

from app.core.config import Settings, get_settings
from app.core.exceptions import ValidationException
from app.core.logging import get_logger
from app.utils.time import DEFAULT_TIMEZONE, ensure_utc, format_display_payload, to_ist

logger = get_logger(__name__)


class Collections:
    USERS = "users"
    AUTH_IDENTITIES = "auth_identities"
    SESSIONS = "sessions"
    EMAIL_VERIFICATIONS = "email_verifications"
    PASSWORD_RESETS = "password_resets"  # noqa: S105
    AUTH_CHALLENGES = "auth_challenges"
    SOCIAL_ACCOUNTS = "social_accounts"
    OAUTH_CONNECTIONS = "oauth_connections"
    MEDIA = "media"
    MEDIA_FOLDERS = "media_folders"
    MEDIA_PROCESSING_JOBS = "media_processing_jobs"
    POSTS = "posts"
    POST_VARIANTS = "post_variants"
    PUBLISH_JOBS = "publish_jobs"
    PUBLISH_ATTEMPTS = "publish_attempts"
    JOB_OUTBOX = "job_outbox"
    SCHEDULED_POSTS = "scheduled_posts"
    NOTIFICATIONS = "notifications"
    ANALYTICS = "analytics"
    ANALYTICS_SNAPSHOTS = "analytics_snapshots"
    USER_SETTINGS = "user_settings"
    ACTIVITY_LOGS = "activity_logs"
    AUDIT_LOGS = "audit_logs"
    WEBHOOK_EVENTS = "webhook_events"
    USAGE_LIMITS = "usage_limits"


def to_object_id(value: str | ObjectId, *, field_name: str = "id") -> ObjectId:
    """Safely convert a string or ObjectId into a BSON ObjectId."""
    if isinstance(value, ObjectId):
        return value
    try:
        return ObjectId(str(value))
    except (InvalidId, TypeError) as exc:
        raise ValidationException(
            message=f"Invalid {field_name} format.",
            details={"field": field_name},
        ) from exc


def serialize_id(value: ObjectId | str | None) -> str | None:
    if value is None:
        return None
    return str(value)


@overload
def serialize_doc(doc: dict[str, Any]) -> dict[str, Any]: ...


@overload
def serialize_doc(doc: None) -> None: ...


def serialize_doc(doc: dict[str, Any] | None) -> dict[str, Any] | None:
    """Convert BSON ObjectIds and UTC datetimes into API-safe IST display payloads."""
    if doc is None:
        return None
    out: dict[str, Any] = {}
    display_times: dict[str, dict[str, str]] = {}
    for k, v in doc.items():
        key = "id" if k == "_id" else k
        if isinstance(v, ObjectId):
            out[key] = str(v)
        elif isinstance(v, datetime):
            utc_dt = ensure_utc(v)
            assert utc_dt is not None
            payload = format_display_payload(utc_dt, DEFAULT_TIMEZONE)
            display_times[key] = payload
            if key == "scheduled_at_utc":
                out[key] = utc_dt.isoformat()
                out["scheduled_date_ist"] = payload["date"]
                out["scheduled_time_ist"] = payload["time"]
                out["scheduled_at_ist"] = payload["datetime"]
            else:
                out[key] = to_ist(utc_dt).isoformat()
        elif isinstance(v, dict):
            out[key] = serialize_doc(v)
        elif isinstance(v, list):
            out[key] = [
                serialize_doc(item)
                if isinstance(item, dict)
                else (
                    to_ist(item).isoformat()
                    if isinstance(item, datetime)
                    else (str(item) if isinstance(item, ObjectId) else item)
                )
                for item in v
            ]
        else:
            out[key] = v
    if display_times:
        out["display_timezone"] = DEFAULT_TIMEZONE
        out["display_times"] = display_times
    return out


class DatabaseManager:
    """Manages PyMongo AsyncMongoClient (FastAPI) and sync MongoClient (Celery)."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._async_client: AsyncMongoClient | None = None
        self._sync_client: MongoClient | None = None

    async def connect_async(self) -> AsyncDatabase:
        if self._async_client is None:
            self._async_client = AsyncMongoClient(
                self._settings.MONGODB_URL,
                tz_aware=True,
                minPoolSize=self._settings.MONGODB_MIN_POOL_SIZE,
                maxPoolSize=self._settings.MONGODB_MAX_POOL_SIZE,
                serverSelectionTimeoutMS=5000,
            )
        db = self._async_client[self._settings.active_database_name]
        await db.command("ping")
        return db

    def get_async_db(self) -> AsyncDatabase:
        if self._async_client is None:
            self._async_client = AsyncMongoClient(
                self._settings.MONGODB_URL,
                tz_aware=True,
                minPoolSize=self._settings.MONGODB_MIN_POOL_SIZE,
                maxPoolSize=self._settings.MONGODB_MAX_POOL_SIZE,
                serverSelectionTimeoutMS=5000,
            )
        return self._async_client[self._settings.active_database_name]

    async def close_async(self) -> None:
        if self._async_client is not None:
            await self._async_client.close()
            self._async_client = None

    def get_sync_db(self) -> Database:
        if self._sync_client is None:
            self._sync_client = MongoClient(
                self._settings.MONGODB_URL,
                tz_aware=True,
                minPoolSize=2,
                maxPoolSize=20,
                serverSelectionTimeoutMS=5000,
            )
        return self._sync_client[self._settings.active_database_name]

    def close_sync(self) -> None:
        if self._sync_client is not None:
            self._sync_client.close()
            self._sync_client = None


_db_manager: DatabaseManager | None = None


def get_db_manager() -> DatabaseManager:
    global _db_manager
    if _db_manager is None:
        _db_manager = DatabaseManager()
    return _db_manager


def reset_db_manager() -> None:
    global _db_manager
    _db_manager = None


def _build_index_definitions() -> dict[str, list[IndexModel]]:
    return {
        Collections.USERS: [
            IndexModel([("email", ASCENDING)], unique=True, name="uniq_email"),
            IndexModel(
                [("email_normalized", ASCENDING)], unique=True, name="uniq_email_normalized"
            ),
            IndexModel(
                [("status", ASCENDING), ("created_at", DESCENDING)], name="idx_user_status_created"
            ),
        ],
        Collections.AUTH_IDENTITIES: [
            IndexModel(
                [("provider", ASCENDING), ("provider_user_id", ASCENDING)],
                unique=True,
                name="uniq_auth_provider_identity",
            ),
            IndexModel([("user_id", ASCENDING)], name="idx_auth_identity_user"),
        ],
        Collections.SESSIONS: [
            IndexModel(
                [("refresh_token_hash", ASCENDING)], unique=True, name="uniq_refresh_token_hash"
            ),
            IndexModel(
                [("user_id", ASCENDING), ("revoked_at", ASCENDING)], name="idx_session_user_revoked"
            ),
            IndexModel(
                [("expires_at", ASCENDING)], expireAfterSeconds=0, name="ttl_session_expires"
            ),
        ],
        Collections.EMAIL_VERIFICATIONS: [
            IndexModel(
                [("token_hash", ASCENDING)], unique=True, name="uniq_email_verify_token_hash"
            ),
            IndexModel(
                [("user_id", ASCENDING), ("created_at", DESCENDING)], name="idx_email_verify_user"
            ),
            IndexModel(
                [("expires_at", ASCENDING)], expireAfterSeconds=0, name="ttl_email_verify_expires"
            ),
        ],
        Collections.PASSWORD_RESETS: [
            IndexModel(
                [("token_hash", ASCENDING)], unique=True, name="uniq_password_reset_token_hash"
            ),
            IndexModel(
                [("user_id", ASCENDING), ("created_at", DESCENDING)], name="idx_password_reset_user"
            ),
            IndexModel(
                [("expires_at", ASCENDING)], expireAfterSeconds=0, name="ttl_password_reset_expires"
            ),
        ],
        Collections.AUTH_CHALLENGES: [
            IndexModel(
                [("challenge_id", ASCENDING)], unique=True, name="uniq_auth_challenge_id"
            ),
            IndexModel(
                [("user_id", ASCENDING), ("purpose", ASCENDING), ("created_at", DESCENDING)],
                name="idx_auth_challenge_user_purpose",
            ),
            IndexModel(
                [("cleanup_at", ASCENDING)],
                expireAfterSeconds=0,
                name="ttl_auth_challenge_cleanup",
            ),
        ],
        Collections.SOCIAL_ACCOUNTS: [
            IndexModel(
                [
                    ("user_id", ASCENDING),
                    ("platform", ASCENDING),
                    ("platform_account_id", ASCENDING),
                ],
                unique=True,
                name="uniq_user_platform_account",
            ),
            IndexModel(
                [("user_id", ASCENDING), ("status", ASCENDING)], name="idx_social_user_status"
            ),
        ],
        Collections.OAUTH_CONNECTIONS: [
            IndexModel(
                [("social_account_id", ASCENDING)], unique=True, name="uniq_oauth_social_account"
            ),
            IndexModel(
                [("user_id", ASCENDING), ("platform", ASCENDING)], name="idx_oauth_user_platform"
            ),
        ],
        Collections.MEDIA: [
            IndexModel(
                [("user_id", ASCENDING), ("created_at", DESCENDING)], name="idx_media_user_created"
            ),
            IndexModel(
                [("user_id", ASCENDING), ("object_key", ASCENDING)],
                unique=True,
                name="uniq_media_user_key",
            ),
            IndexModel(
                [("user_id", ASCENDING), ("folder_id", ASCENDING), ("status", ASCENDING)],
                name="idx_media_folder",
            ),
            IndexModel(
                [("status", ASCENDING), ("created_at", ASCENDING)], name="idx_media_status_created"
            ),
        ],
        Collections.MEDIA_FOLDERS: [
            IndexModel(
                [("user_id", ASCENDING), ("name_normalized", ASCENDING)],
                unique=True,
                name="uniq_folder_user_name",
            ),
        ],
        Collections.MEDIA_PROCESSING_JOBS: [
            IndexModel(
                [("user_id", ASCENDING), ("created_at", DESCENDING)],
                name="idx_media_proc_user_created",
            ),
            IndexModel(
                [("status", ASCENDING), ("updated_at", DESCENDING)],
                name="idx_media_proc_status_updated",
            ),
        ],
        Collections.POSTS: [
            IndexModel(
                [("user_id", ASCENDING), ("created_at", DESCENDING)], name="idx_posts_user_created"
            ),
            IndexModel(
                [("user_id", ASCENDING), ("status", ASCENDING), ("created_at", DESCENDING)],
                name="idx_posts_user_status",
            ),
        ],
        Collections.POST_VARIANTS: [
            IndexModel(
                [("post_id", ASCENDING), ("social_account_id", ASCENDING)],
                unique=True,
                name="uniq_variant_post_account",
            ),
            IndexModel(
                [("user_id", ASCENDING), ("post_id", ASCENDING)], name="idx_variant_user_post"
            ),
        ],
        Collections.PUBLISH_JOBS: [
            IndexModel(
                [("operation_id", ASCENDING), ("social_account_id", ASCENDING)],
                unique=True,
                name="uniq_publish_op_account",
            ),
            IndexModel(
                [("idempotency_key", ASCENDING)], unique=True, name="uniq_publish_idempotency"
            ),
            IndexModel(
                [("status", ASCENDING), ("scheduled_for", ASCENDING)],
                name="idx_publish_status_sched",
            ),
            IndexModel(
                [("user_id", ASCENDING), ("post_id", ASCENDING), ("created_at", DESCENDING)],
                name="idx_publish_user_post",
            ),
            IndexModel(
                [("status", ASCENDING), ("lease_expires_at", ASCENDING)], name="idx_publish_lease"
            ),
            IndexModel(
                [("status", ASCENDING), ("next_verify_at", ASCENDING)], name="idx_publish_verify"
            ),
        ],
        Collections.PUBLISH_ATTEMPTS: [
            IndexModel(
                [("job_id", ASCENDING), ("attempt_number", ASCENDING)],
                unique=True,
                name="uniq_attempt_job_num",
            ),
            IndexModel(
                [("user_id", ASCENDING), ("created_at", DESCENDING)],
                name="idx_attempt_user_created",
            ),
        ],
        Collections.JOB_OUTBOX: [
            IndexModel([("job_id", ASCENDING)], unique=True, name="uniq_outbox_job"),
            IndexModel(
                [("status", ASCENDING), ("next_attempt_at", ASCENDING)], name="idx_outbox_pending"
            ),
        ],
        Collections.SCHEDULED_POSTS: [
            IndexModel(
                [("post_id", ASCENDING), ("schedule_version", ASCENDING)],
                unique=True,
                name="uniq_scheduled_post_version",
            ),
            IndexModel(
                [("status", ASCENDING), ("scheduled_at_utc", ASCENDING)],
                name="idx_sched_status_time",
            ),
            IndexModel(
                [("user_id", ASCENDING), ("scheduled_at_utc", ASCENDING)],
                name="idx_sched_user_time",
            ),
        ],
        Collections.NOTIFICATIONS: [
            IndexModel(
                [("user_id", ASCENDING), ("created_at", DESCENDING)], name="idx_notif_user_created"
            ),
            IndexModel(
                [("user_id", ASCENDING), ("is_read", ASCENDING), ("created_at", DESCENDING)],
                name="idx_notif_user_read",
            ),
        ],
        Collections.ANALYTICS: [
            IndexModel(
                [
                    ("user_id", ASCENDING),
                    ("social_account_id", ASCENDING),
                    ("external_post_id", ASCENDING),
                ],
                unique=True,
                name="uniq_analytics_account_ext_post",
            ),
            IndexModel(
                [("user_id", ASCENDING), ("synced_at", DESCENDING)],
                name="idx_analytics_user_synced",
            ),
        ],
        Collections.ANALYTICS_SNAPSHOTS: [
            IndexModel(
                [
                    ("user_id", ASCENDING),
                    ("publication_id", ASCENDING),
                    ("collected_at", DESCENDING),
                ],
                name="idx_snapshot_user_pub_time",
            ),
            IndexModel(
                [
                    ("user_id", ASCENDING),
                    ("social_account_id", ASCENDING),
                    ("external_post_id", ASCENDING),
                    ("collected_at", DESCENDING),
                ],
                name="idx_snapshot_user_acct_ext_time",
            ),
        ],
        Collections.USER_SETTINGS: [
            IndexModel([("user_id", ASCENDING)], unique=True, name="uniq_user_settings"),
        ],
        Collections.ACTIVITY_LOGS: [
            IndexModel(
                [("user_id", ASCENDING), ("created_at", DESCENDING)],
                name="idx_activity_user_created",
            ),
        ],
        Collections.AUDIT_LOGS: [
            IndexModel(
                [("actor_id", ASCENDING), ("created_at", DESCENDING)],
                name="idx_audit_actor_created",
            ),
            IndexModel(
                [("action", ASCENDING), ("created_at", DESCENDING)], name="idx_audit_action_created"
            ),
        ],
        Collections.WEBHOOK_EVENTS: [
            IndexModel(
                [("provider", ASCENDING), ("event_id", ASCENDING)],
                unique=True,
                name="uniq_webhook_provider_event",
            ),
            IndexModel(
                [("expires_at", ASCENDING)], expireAfterSeconds=0, name="ttl_webhook_expires"
            ),
        ],
        Collections.USAGE_LIMITS: [
            IndexModel(
                [("user_id", ASCENDING), ("period_key", ASCENDING), ("metric", ASCENDING)],
                unique=True,
                name="uniq_usage_user_period_metric",
            ),
        ],
    }


async def ensure_indexes(db: AsyncDatabase) -> None:
    """Create all MongoDB indexes idempotently."""
    definitions = _build_index_definitions()
    for collection_name, indexes in definitions.items():
        await db[collection_name].create_indexes(indexes)
    logger.info("mongodb_indexes_ensured", collections=len(definitions))


def ensure_indexes_sync(db: Database) -> None:
    """Create all MongoDB indexes idempotently (synchronous version for scripts/workers)."""
    definitions = _build_index_definitions()
    for collection_name, indexes in definitions.items():
        db[collection_name].create_indexes(indexes)
