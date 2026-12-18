from datetime import datetime
from typing import Any

from pydantic import Field, field_validator

from app.enums.post import PostStatus, PublishJobStatus, ScheduledPostStatus
from app.enums.social import SocialPlatform
from app.schemas.common import ISTResponseModel, StrictRequestSchema
from app.utils.time import DEFAULT_TIMEZONE, parse_indian_or_iso_datetime


class PublishConfirmRequest(StrictRequestSchema):
    confirm_publish: bool | None = Field(
        default=None,
        description="Must be true (or publish_now=true) to confirm immediate publication.",
    )
    publish_now: bool | None = Field(
        default=None,
        description="Alternative Swagger flag for confirming immediate multi-platform publishing.",
    )
    expected_version: int | None = Field(
        default=None,
        ge=1,
        description="Optional draft version for optimistic concurrency control.",
    )
    platforms: list[SocialPlatform] | None = Field(
        default=None,
        max_length=25,
        description="Optional list of platforms to publish; omitted enabled variants are marked skipped.",
    )
    account_ids: list[str] | None = Field(default=None, max_length=25)
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)


class RetryPublishRequest(StrictRequestSchema):
    job_ids: list[str] | None = Field(default=None, max_length=25)


class SchedulePostRequest(StrictRequestSchema):
    scheduled_at: datetime
    timezone: str = Field(default=DEFAULT_TIMEZONE, max_length=64)
    expected_version: int = Field(ge=1)
    confirm_schedule: bool = True

    @field_validator("scheduled_at", mode="before")
    @classmethod
    def _parse_scheduled_at(cls, value: Any) -> Any:
        return parse_indian_or_iso_datetime(value)


class ReschedulePostRequest(StrictRequestSchema):
    scheduled_at: datetime
    timezone: str = Field(default=DEFAULT_TIMEZONE, max_length=64)
    expected_version: int = Field(ge=1)

    @field_validator("scheduled_at", mode="before")
    @classmethod
    def _parse_scheduled_at(cls, value: Any) -> Any:
        return parse_indian_or_iso_datetime(value)


class PublishJobOut(ISTResponseModel):
    id: str
    operation_id: str
    post_id: str
    variant_id: str
    social_account_id: str
    platform: SocialPlatform
    account_username: str | None = None
    account_display_name: str | None = None
    account_profile_image_url: str | None = None
    post_format: str | None = None
    content_type: str | None = None
    status: PublishJobStatus
    attempt_count: int
    max_attempts: int
    creation_id: str | None = None
    external_post_id: str | None = None
    external_post_url: str | None = None
    first_comment_status: str | None = None
    first_comment_id: str | None = None
    first_comment_error: str | None = None
    comment_control_status: str | None = None
    comment_control_error: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    manual_share_data: dict[str, Any] | None = None
    scheduled_for: datetime | None = None
    requested_at: datetime | None = None
    started_at: datetime | None = None
    upload_started_at: datetime | None = None
    upload_completed_at: datetime | None = None
    published_at: datetime | None = None
    completed_at: datetime | None = None
    upload_progress_pct: int | None = None
    processing_stage: str | None = None
    status_message: str | None = None
    provider_upload_status: str | None = None
    provider_processing_status: str | None = None
    provider_visibility_status: str | None = None
    verify_attempts: int = 0
    next_verify_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class PublishStatusResponse(ISTResponseModel):
    post_id: str
    post_status: PostStatus
    operation_id: str | None = None
    total_jobs: int
    completed_jobs: int
    processing_jobs: int = 0
    failed_jobs: int
    pending_jobs: int
    skipped_jobs: int = 0
    requested_at: datetime | None = None
    updated_at: datetime | None = None
    jobs: list[PublishJobOut] = Field(default_factory=list)


class ScheduledPostOut(ISTResponseModel):
    id: str
    post_id: str
    user_id: str
    scheduled_at_utc: datetime
    scheduled_date_ist: str | None = None
    scheduled_time_ist: str | None = None
    scheduled_at_ist: str | None = None
    user_timezone: str
    status: ScheduledPostStatus
    schedule_version: int
    operation_id: str | None = None
    last_error: str | None = None
    created_at: datetime
    updated_at: datetime
