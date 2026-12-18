from enum import StrEnum


class PostStatus(StrEnum):
    DRAFT = "draft"
    SCHEDULED = "scheduled"
    PUBLISHING = "publishing"
    PUBLISHED = "published"
    PARTIALLY_PUBLISHED = "partially_published"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PublishJobStatus(StrEnum):
    PENDING = "pending"
    QUEUED = "queued"
    PROCESSING = "processing"
    UPLOADING_MEDIA = "uploading_media"
    PUBLISHING = "publishing"
    PUBLISHED = "published"
    RETRYING = "retrying"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class ScheduledPostStatus(StrEnum):
    SCHEDULED = "scheduled"
    CLAIMING = "claiming"
    TRIGGERED = "triggered"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class OutboxStatus(StrEnum):
    PENDING = "pending"
    DISPATCHED = "dispatched"
    FAILED = "failed"


class PublicationStatus(StrEnum):
    PUBLISHED = "published"
    DELETED_EXTERNALLY = "deleted_externally"
    DELETED_THROUGH_SOCIALSPHERE = "deleted_through_socialsphere"
    ACCOUNT_DISCONNECTED = "account_disconnected"
    PERMISSION_REQUIRED = "permission_required"
    PUBLICATION_INACCESSIBLE = "publication_inaccessible"
    SYNCHRONIZATION_FAILED = "synchronization_failed"
    STATUS_UNAVAILABLE = "status_unavailable"


class AnalyticsSyncStatus(StrEnum):
    SYNCED = "synced"
    STALE = "stale"
    PROCESSING = "processing"
    ACCOUNT_DISCONNECTED = "account_disconnected"
    PERMISSION_REQUIRED = "permission_required"
    UNAVAILABLE = "unavailable"
    UNSUPPORTED = "unsupported"
    FAILED = "failed"
    NEVER_SYNCED = "never_synced"
