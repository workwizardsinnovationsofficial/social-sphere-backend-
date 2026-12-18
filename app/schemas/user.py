from datetime import datetime

from pydantic import EmailStr, Field

from app.schemas.common import ISTResponseModel, StrictRequestSchema


class UpdateProfileRequest(StrictRequestSchema):
    name: str | None = Field(default=None, min_length=2, max_length=100)
    avatar_url: str | None = Field(default=None, max_length=500)
    avatar_preset: str | None = Field(default=None, max_length=32)
    cover_theme: str | None = Field(default=None, max_length=32)
    handle: str | None = Field(default=None, max_length=40)
    brand_name: str | None = Field(default=None, max_length=120)
    industry: str | None = Field(default=None, max_length=80)
    country: str | None = Field(default=None, max_length=80)
    city: str | None = Field(default=None, max_length=80)
    website: str | None = Field(default=None, max_length=300)
    brand_description: str | None = Field(default=None, max_length=500)
    phone: str | None = Field(default=None, max_length=32)


class UserSettingsOut(ISTResponseModel):
    user_id: str
    timezone: str
    language: str
    default_ai_tone: str
    email_notifications_enabled: bool
    publish_failure_alerts: bool
    token_expiry_alerts: bool
    scheduled_reminders: bool
    updated_at: datetime


class UpdateSettingsRequest(StrictRequestSchema):
    timezone: str | None = Field(default=None, max_length=64)
    language: str | None = Field(default=None, max_length=16)
    default_ai_tone: str | None = Field(default=None, max_length=50)
    email_notifications_enabled: bool | None = None
    publish_failure_alerts: bool | None = None
    token_expiry_alerts: bool | None = None
    scheduled_reminders: bool | None = None


class DeleteAccountRequest(StrictRequestSchema):
    password: str | None = Field(default=None, max_length=128)
    confirm_text: str = Field(pattern=r"^DELETE$")


class UserExportSummary(ISTResponseModel):
    exported_at: datetime
    email: EmailStr
    collections_included: list[str]
