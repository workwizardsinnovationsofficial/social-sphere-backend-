from enum import StrEnum


class NotificationType(StrEnum):
    EMAIL_VERIFICATION_REMINDER = "email_verification_reminder"
    PUBLISH_SUCCESS = "publish_success"
    PUBLISH_FAILURE = "publish_failure"
    PARTIAL_PUBLISH = "partial_publish"
    SCHEDULED_REMINDER = "scheduled_reminder"
    TOKEN_EXPIRING = "token_expiring"  # noqa: S105
    RECONNECT_REQUIRED = "reconnect_required"
    SYSTEM = "system"


class NotificationChannel(StrEnum):
    IN_APP = "in_app"
    EMAIL = "email"
