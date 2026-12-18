from datetime import datetime
from typing import Any

from bson import ObjectId
from pydantic import Field

from app.enums.notification import NotificationChannel, NotificationType
from app.enums.post import (
    AnalyticsSyncStatus,
    OutboxStatus,
    PublicationStatus,
    PublishJobStatus,
    ScheduledPostStatus,
)
from app.enums.social import SocialPlatform
from app.enums.webhook import WebhookProvider
from app.models.base import MongoBaseModel


class PublishJobDocument(MongoBaseModel):
    user_id: ObjectId
    post_id: ObjectId
    variant_id: ObjectId
    social_account_id: ObjectId
    platform: SocialPlatform
    account_username: str | None = None
    account_display_name: str | None = None
    account_profile_image_url: str | None = None
    post_format: str | None = None
    content_type: str | None = None
    operation_id: str
    idempotency_key: str
    client_idempotency_key: str | None = None
    snapshot: dict[str, Any]
    status: PublishJobStatus = PublishJobStatus.PENDING
    attempt_count: int = 0
    max_attempts: int = 3
    worker_id: str | None = None
    lease_expires_at: datetime | None = None
    creation_id: str | None = None
    external_post_id: str | None = None
    external_post_url: str | None = None
    provider_ids: dict[str, Any] = Field(default_factory=dict)
    first_comment_status: str | None = None
    first_comment_id: str | None = None
    first_comment_error: str | None = None
    comment_control_status: str | None = None
    comment_control_error: str | None = None
    webhook_delivery_status: str | None = None
    webhook_delivery_errors: list[dict[str, Any]] = Field(default_factory=list)
    webhook_delivery_updated_at: datetime | None = None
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
    publication_status: str = PublicationStatus.PUBLISHED.value
    provider_status: str | None = None
    publication_status_checked_at: datetime | None = None
    publication_status_reason: str | None = None
    deleted_at: datetime | None = None
    deletion_source: str | None = None
    deleted_from_provider_at: datetime | None = None
    deleted_locally_at: datetime | None = None
    hidden_from_history: bool = False
    deletion_mode: str | None = None
    analytics_sync_status: str = AnalyticsSyncStatus.NEVER_SYNCED.value
    analytics_permission_status: str | None = None
    analytics_last_attempted_at: datetime | None = None
    analytics_last_synced_at: datetime | None = None


class PublishAttemptDocument(MongoBaseModel):
    user_id: ObjectId
    job_id: ObjectId
    post_id: ObjectId
    social_account_id: ObjectId
    platform: SocialPlatform
    attempt_number: int
    status: PublishJobStatus
    http_status: int | None = None
    provider_request_id: str | None = None
    external_post_id: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    duration_ms: int | None = None
    started_at: datetime
    finished_at: datetime | None = None


class JobOutboxDocument(MongoBaseModel):
    job_id: ObjectId
    user_id: ObjectId
    post_id: ObjectId
    task_name: str
    queue_name: str
    payload: dict[str, Any]
    status: OutboxStatus = OutboxStatus.PENDING
    attempts: int = 0
    next_attempt_at: datetime
    dispatched_at: datetime | None = None
    last_error: str | None = None


class ScheduledPostDocument(MongoBaseModel):
    user_id: ObjectId
    post_id: ObjectId
    scheduled_at_utc: datetime
    user_timezone: str = "Asia/Kolkata"
    status: ScheduledPostStatus = ScheduledPostStatus.SCHEDULED
    schedule_version: int = 1
    draft_version: int
    media_ids: list[ObjectId] = Field(default_factory=list)
    operation_id: str | None = None
    last_error: str | None = None
    claimed_at: datetime | None = None
    triggered_at: datetime | None = None


class NotificationDocument(MongoBaseModel):
    user_id: ObjectId
    type: NotificationType
    channel: NotificationChannel = NotificationChannel.IN_APP
    title: str
    message: str
    is_read: bool = False
    read_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class AnalyticsDocument(MongoBaseModel):
    user_id: ObjectId
    social_account_id: ObjectId
    platform: SocialPlatform
    post_id: ObjectId | None = None
    publication_id: ObjectId | None = None
    external_post_id: str
    post_format: str | None = None
    content_type: str | None = None
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    saves: int | None = None
    reposts: int | None = None
    views: int | None = None
    impressions: int | None = None
    reach: int | None = None
    engagement: int | None = None
    total_interactions: int | None = None
    interactions_is_calculated: bool = False
    interactions_included_metrics: list[str] = Field(default_factory=list)
    profile_visits: int | None = None
    follows: int | None = None
    profile_activity: int | None = None
    profile_activity_breakdown: dict[str, int] = Field(default_factory=dict)
    replies: int | None = None
    exits: int | None = None
    taps_forward: int | None = None
    taps_back: int | None = None
    swipe_forward: int | None = None
    navigation_total: int | None = None
    avg_watch_time_ms: int | None = None
    total_watch_time_ms: int | None = None
    skip_rate: float | None = None
    replays: int | None = None
    clicks: int | None = None
    pin_clicks: int | None = None
    outbound_clicks: int | None = None
    subscribers_gained: int | None = None
    subscribers_lost: int | None = None
    estimated_minutes_watched: float | None = None
    average_view_duration_seconds: float | None = None
    average_view_percentage: float | None = None
    video_3s_views: int | None = None
    reactions_breakdown: dict[str, int] = Field(default_factory=dict)
    daily_metrics: list[dict[str, Any]] = Field(default_factory=list)
    processing_delay_note: str | None = None
    views_breakdown: dict[str, int] | None = None
    interactions_breakdown: dict[str, int] | None = None
    top_sources_of_views: list[dict[str, Any]] = Field(default_factory=list)
    audience_demographics: dict[str, Any] | None = None
    metric_availability: dict[str, dict[str, Any]] = Field(default_factory=dict)
    provider_media: dict[str, Any] = Field(default_factory=dict)
    story_status: str | None = None
    data_freshness: str | None = None
    supported: bool = True
    unsupported_reason: str | None = None
    last_sync_error: str | None = None
    last_attempted_at: datetime | None = None
    synced_at: datetime


class AnalyticsSnapshotDocument(MongoBaseModel):
    user_id: ObjectId
    publication_id: ObjectId
    post_id: ObjectId | None = None
    social_account_id: ObjectId
    platform: SocialPlatform
    external_post_id: str
    content_type: str
    post_format: str | None = None
    reporting_period: str = "lifetime"
    data_source: str = "provider_api"
    provider_api_version: str = "v1"
    story_status: str | None = None
    metrics: dict[str, Any] = Field(default_factory=dict)
    metric_availability: dict[str, dict[str, Any]] = Field(default_factory=dict)
    collected_at: datetime


class ActivityLogDocument(MongoBaseModel):
    user_id: ObjectId
    action: str
    resource_type: str
    resource_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    ip_address: str | None = None


class AuditLogDocument(MongoBaseModel):
    actor_id: ObjectId | None = None
    actor_role: str | None = None
    action: str
    target_type: str
    target_id: str | None = None
    status: str = "success"
    ip_address: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class WebhookEventDocument(MongoBaseModel):
    provider: WebhookProvider
    event_id: str
    event_type: str
    signature_verified: bool = True
    payload_summary: dict[str, Any] = Field(default_factory=dict)
    processed: bool = False
    expires_at: datetime
