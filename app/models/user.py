from datetime import datetime
from typing import Any

from bson import ObjectId
from pydantic import Field

from app.enums.user import AuthProvider, UserRole, UserStatus
from app.models.base import MongoBaseModel


class UserDocument(MongoBaseModel):
    name: str
    email: str
    email_normalized: str
    password_hash: str | None = None
    role: UserRole = UserRole.USER
    status: UserStatus = UserStatus.ACTIVE
    is_verified: bool = False
    verified_at: datetime | None = None
    avatar_url: str | None = None
    timezone: str = "Asia/Kolkata"
    language: str = "en"
    failed_login_attempts: int = 0
    locked_until: datetime | None = None
    last_login_at: datetime | None = None
    two_factor_enabled: bool = False
    two_factor_method: str = "email"
    two_factor_enabled_at: datetime | None = None
    two_factor_updated_at: datetime | None = None
    password_changed_at: datetime | None = None


class AuthChallengeDocument(MongoBaseModel):
    challenge_id: str
    user_id: ObjectId
    email_normalized: str
    purpose: str
    otp_digest: str
    expires_at: datetime
    cleanup_at: datetime
    attempt_count: int = 0
    resend_count: int = 0
    last_sent_at: datetime
    consumed_at: datetime | None = None
    invalidated_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class AuthIdentityDocument(MongoBaseModel):
    user_id: ObjectId
    provider: AuthProvider
    provider_user_id: str
    email: str | None = None
    email_verified: bool = False
    profile_data: dict[str, Any] = Field(default_factory=dict)


class SessionDocument(MongoBaseModel):
    user_id: ObjectId
    refresh_token_hash: str
    auth_provider: AuthProvider = AuthProvider.LOCAL
    user_agent: str | None = None
    ip_address: str | None = None
    token_family_id: str
    expires_at: datetime
    last_used_at: datetime
    revoked_at: datetime | None = None
    revoked_reason: str | None = None


class EmailVerificationDocument(MongoBaseModel):
    user_id: ObjectId
    email_normalized: str
    token_hash: str
    expires_at: datetime
    consumed_at: datetime | None = None


class PasswordResetDocument(MongoBaseModel):
    user_id: ObjectId
    email_normalized: str
    token_hash: str
    expires_at: datetime
    consumed_at: datetime | None = None


class UserSettingsDocument(MongoBaseModel):
    user_id: ObjectId
    timezone: str = "Asia/Kolkata"
    language: str = "en"
    default_ai_tone: str = "professional"
    email_notifications_enabled: bool = True
    publish_failure_alerts: bool = True
    token_expiry_alerts: bool = True
    scheduled_reminders: bool = True


class UsageLimitDocument(MongoBaseModel):
    user_id: ObjectId
    period_key: str
    metric: str
    count: int = 0
    limit: int
