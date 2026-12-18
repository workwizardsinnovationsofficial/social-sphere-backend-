from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.enums.social import SocialPlatform
from app.schemas.common import ISTResponseModel, StrictRequestSchema


class PlatformMetricSummary(BaseModel):
    platform: SocialPlatform
    published_count: int
    failed_count: int


class DashboardSummaryOut(ISTResponseModel):
    generated_at: datetime | None = None
    total_connected_accounts: int
    total_drafts: int
    total_published_posts: int
    total_scheduled_posts: int
    total_failed_posts: int
    platform_publishing_counts: list[PlatformMetricSummary] = Field(default_factory=list)
    account_health: list[dict[str, Any]] = Field(default_factory=list)
    recent_publishing_activity: list[dict[str, Any]] = Field(default_factory=list)
    upcoming_scheduled_posts: list[dict[str, Any]] = Field(default_factory=list)
    recent_notifications: list[dict[str, Any]] = Field(default_factory=list)


class PostAnalyticsOut(ISTResponseModel):
    id: str
    publication_id: str | None = None
    social_account_id: str
    platform: SocialPlatform
    post_id: str | None = None
    external_post_id: str
    post_format: str | None = None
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
    profile_visits: int | None = None
    follows: int | None = None
    supported: bool = True
    unsupported_reason: str | None = None
    data_freshness: str | None = None
    synced_at: datetime


MetricStatus = Literal[
    "available",
    "unavailable",
    "unsupported",
    "pending",
    "processing",
    "permission_required",
    "expired",
    "temporarily_failed",
    "stale",
]


class MetricAvailabilityOut(BaseModel):
    status: MetricStatus
    reason: str | None = None
    source_metric: str | None = None


class HistoryMediaItemOut(BaseModel):
    id: str | None = None
    media_type: str = "image"
    mime_type: str | None = None
    filename: str | None = None
    preview_url: str | None = None
    original_url: str | None = None
    published_url: str | None = None
    thumbnail_url: str | None = None
    provider_url: str | None = None
    variant_kind: str = "original"
    is_archived: bool = False
    width: int | None = None
    height: int | None = None
    duration_seconds: float | None = None
    file_size_bytes: int | None = None


class HistoryAnalyticsPreviewOut(BaseModel):
    views: int | None = None
    reach: int | None = None
    impressions: int | None = None
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    saves: int | None = None
    clicks: int | None = None
    total_interactions: int | None = None
    replies: int | None = None
    synced_at: datetime | None = None
    last_attempted_at: datetime | None = None
    story_status: str | None = None
    data_freshness: str | None = None


class HistoryPublicationOut(ISTResponseModel):
    id: str
    publication_id: str
    post_id: str
    variant_id: str
    operation_id: str
    social_account_id: str
    platform: SocialPlatform
    account_username: str | None = None
    account_display_name: str | None = None
    account_profile_image_url: str | None = None
    account_status: str | None = None
    account_disconnected: bool = False
    disconnected_message: str | None = None
    content_type: str
    post_format: str | None = None
    status: str
    publication_status: str = "published"
    provider_status: str | None = None
    publication_status_reason: str | None = None
    publication_status_checked_at: datetime | None = None
    analytics_sync_status: str = "never_synced"
    analytics_permission_status: str | None = None
    visibility: str | None = None
    deleted_at: datetime | None = None
    deleted_at_ist: str | None = None
    deletion_source: str | None = None
    deletion_supported: bool = False
    external_post_id: str | None = None
    creation_id: str | None = None
    external_post_url: str | None = None
    caption: str = ""
    media_items: list[HistoryMediaItemOut] = Field(default_factory=list)
    first_comment_status: str | None = None
    first_comment_error: str | None = None
    comment_control_status: str | None = None
    comment_control_error: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    attempt_count: int = 0
    insights_eligible: bool = False
    insights_ineligible_reason: str | None = None
    story_status: str | None = None
    requested_at: datetime | None = None
    upload_started_at: datetime | None = None
    upload_completed_at: datetime | None = None
    upload_progress_pct: int | None = None
    processing_stage: str | None = None
    status_message: str | None = None
    provider_upload_status: str | None = None
    provider_processing_status: str | None = None
    provider_visibility_status: str | None = None
    published_at: datetime | None = None
    published_date_ist: str | None = None
    published_time_ist: str | None = None
    last_successful_sync_at: datetime | None = None
    last_attempted_sync_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    analytics_preview: HistoryAnalyticsPreviewOut | None = None
    provider_ids: dict[str, Any] = Field(default_factory=dict)
    whatsapp_details: dict[str, Any] | None = None
    telegram_details: dict[str, Any] | None = None
    linkedin_details: dict[str, Any] | None = None


class InsightsOverviewOut(BaseModel):
    views: int | None = None
    impressions: int | None = None
    accounts_reached: int | None = None
    total_interactions: int | None = None
    interactions_label: str = "Total Interactions"
    interactions_is_calculated: bool = False
    interactions_included_metrics: list[str] = Field(default_factory=list)
    interactions_formula_note: str | None = None
    profile_activity: int | None = None
    replies: int | None = None
    clicks: int | None = None
    total_watch_time_ms: int | None = None
    avg_watch_time_ms: int | None = None
    navigation_actions: int | None = None


class InsightsEngagementOut(BaseModel):
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    saves: int | None = None
    reposts: int | None = None
    replies: int | None = None


class FollowerBreakdownOut(BaseModel):
    supported: bool = False
    followers: int | None = None
    non_followers: int | None = None
    followers_pct: float | None = None
    non_followers_pct: float | None = None
    reason: str | None = None


class SourceItemOut(BaseModel):
    label: str
    value: int
    pct: float | None = None


class ViewsBreakdownOut(BaseModel):
    total_views: int | None = None
    accounts_reached: int | None = None
    follower_breakdown: FollowerBreakdownOut = Field(default_factory=FollowerBreakdownOut)
    top_sources: list[SourceItemOut] = Field(default_factory=list)
    top_sources_supported: bool = False
    top_sources_reason: str | None = None


class InteractionsBreakdownOut(BaseModel):
    total_interactions: int | None = None
    interactions_label: str = "Total Interactions"
    is_calculated: bool = False
    included_metrics: list[str] = Field(default_factory=list)
    formula_note: str | None = None
    follower_breakdown: FollowerBreakdownOut = Field(default_factory=FollowerBreakdownOut)
    items: list[SourceItemOut] = Field(default_factory=list)


class ProfileActivityOut(BaseModel):
    attribution: str = "media_attributed"
    total: int | None = None
    profile_visits: int | None = None
    follows: int | None = None
    action_breakdown: dict[str, int] = Field(default_factory=dict)
    supported: bool = False
    reason: str | None = None


class ReelPerformanceOut(BaseModel):
    applicable: bool = False
    total_watch_time_ms: int | None = None
    total_watch_time_formatted: str | None = None
    avg_watch_time_ms: int | None = None
    avg_watch_time_formatted: str | None = None
    skip_rate: float | None = None
    replays: int | None = None
    retention_curve_supported: bool = False
    retention_curve_note: str = (
        "Video retention curve data is not exposed by Instagram Graph API v22.0."
    )


class StoryNavigationOut(BaseModel):
    applicable: bool = False
    story_status: str | None = None
    total_navigation: int | None = None
    taps_forward: int | None = None
    taps_back: int | None = None
    swipe_forward: int | None = None
    exits: int | None = None
    viewer_list_supported: bool = False
    viewer_list_note: str = (
        "Instagram Graph API v22.0 does not expose individual Story viewer identities."
    )


class DemographicEntryOut(BaseModel):
    label: str
    value: int
    pct: float


class AudienceDemographicsOut(BaseModel):
    account_level: bool = True
    disclaimer: str = "Account audience demographics — not specific to this publication."
    eligible: bool = False
    status: str | None = None
    metric_source: str | None = None
    timeframe: str | None = None
    reason: str | None = None
    gender: list[DemographicEntryOut] = Field(default_factory=list)
    age: list[DemographicEntryOut] = Field(default_factory=list)
    country: list[DemographicEntryOut] = Field(default_factory=list)
    city: list[DemographicEntryOut] = Field(default_factory=list)


class InstagramInsightsOut(ISTResponseModel):
    publication_id: str
    post_id: str
    platform: SocialPlatform
    connected_account: dict[str, Any]
    external_post_id: str | None = None
    creation_id: str | None = None
    content_type: str
    post_format: str | None = None
    published_at: datetime | None = None
    published_date_ist: str | None = None
    published_time_ist: str | None = None
    caption: str = ""
    media_items: list[HistoryMediaItemOut] = Field(default_factory=list)
    provider_media: dict[str, Any] = Field(default_factory=dict)
    permalink: str | None = None
    publishing_status: str
    publication_status: str = "published"
    provider_status: str | None = None
    publication_status_reason: str | None = None
    publication_status_checked_at: datetime | None = None
    analytics_sync_status: str = "never_synced"
    analytics_permission_status: str | None = None
    visibility: str | None = None
    deleted_at: datetime | None = None
    deleted_at_ist: str | None = None
    deletion_source: str | None = None
    account_disconnected: bool = False
    disconnected_message: str | None = None
    deletion_supported: bool = False
    is_shorts: bool = False
    story_status: str | None = None
    overview: InsightsOverviewOut = Field(default_factory=InsightsOverviewOut)
    engagement: InsightsEngagementOut = Field(default_factory=InsightsEngagementOut)
    views_breakdown: ViewsBreakdownOut = Field(default_factory=ViewsBreakdownOut)
    interactions_breakdown: InteractionsBreakdownOut = Field(
        default_factory=InteractionsBreakdownOut
    )
    profile_activity: ProfileActivityOut = Field(default_factory=ProfileActivityOut)
    reel_performance: ReelPerformanceOut = Field(default_factory=ReelPerformanceOut)
    story_navigation: StoryNavigationOut = Field(default_factory=StoryNavigationOut)
    audience_demographics: AudienceDemographicsOut = Field(
        default_factory=AudienceDemographicsOut
    )
    youtube_metrics: dict[str, Any] | None = None
    platform_metrics: dict[str, Any] = Field(default_factory=dict)
    reactions_breakdown: dict[str, int] = Field(default_factory=dict)
    processing_delay_note: str | None = None
    metric_availability: dict[str, MetricAvailabilityOut] = Field(default_factory=dict)
    last_updated_at: datetime | None = None
    last_updated_ist: str | None = None
    last_attempted_at: datetime | None = None
    last_attempted_ist: str | None = None
    data_freshness: str = "never_synced"
    snapshot_count: int = 0
    stale_warning: str | None = None
    safe_error: str | None = None
    permission_required: bool = False
    missing_permissions: list[str] = Field(default_factory=list)
    refresh_cooldown_remaining_seconds: int = 0
    provider_api_version: str = "v22.0"
    provider_ids: dict[str, Any] = Field(default_factory=dict)
    whatsapp_details: dict[str, Any] | None = None
    telegram_details: dict[str, Any] | None = None
    linkedin_details: dict[str, Any] | None = None


class TrendPointOut(BaseModel):
    collected_at: datetime
    label_ist: str
    date_ist: str
    time_ist: str
    views: int | None = None
    reach: int | None = None
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    saves: int | None = None
    reposts: int | None = None
    total_interactions: int | None = None
    profile_visits: int | None = None
    follows: int | None = None
    replies: int | None = None
    avg_watch_time_ms: int | None = None
    total_watch_time_ms: int | None = None


class InsightsTrendsOut(BaseModel):
    publication_id: str
    content_type: str
    range: str
    metric_type: str = "cumulative_lifetime_snapshots"
    has_enough_points: bool = False
    note: str
    points: list[TrendPointOut] = Field(default_factory=list)


class InstagramCommentReplyOut(BaseModel):
    id: str
    username: str | None = None
    text: str
    timestamp: str | None = None
    timestamp_ist: str | None = None
    hidden: bool = False


class InstagramCommentOut(BaseModel):
    id: str
    username: str | None = None
    text: str
    timestamp: str | None = None
    timestamp_ist: str | None = None
    hidden: bool = False
    replies: list[InstagramCommentReplyOut] = Field(default_factory=list)


class InstagramCommentsListOut(BaseModel):
    publication_id: str
    external_post_id: str | None = None
    supported: bool = False
    can_moderate: bool = False
    permission_required: bool = False
    reason: str | None = None
    total_count: int | None = None
    next_cursor: str | None = None
    has_more: bool = False
    items: list[InstagramCommentOut] = Field(default_factory=list)


class InstagramCommentReplyRequest(StrictRequestSchema):
    message: str = Field(min_length=1, max_length=1000)


class InstagramCommentModerateRequest(StrictRequestSchema):
    action: Literal["hide", "unhide", "delete"]
    confirm: bool = Field(
        default=False,
        description="Must be true for destructive delete actions.",
    )


class DeletePublicationRequest(StrictRequestSchema):
    mode: Literal["delete_from_social", "remove_from_history", "delete_both"]
    confirm: bool = Field(
        default=False,
        description="Explicit user confirmation required to delete publication from social media or history.",
    )


class DeletePublicationOut(BaseModel):
    publication_id: str
    platform: SocialPlatform
    mode: str
    supports_api_delete: bool
    deleted_from_provider: bool = False
    removed_from_history: bool = False
    publication_status: str
    external_post_url: str | None = None
    message: str


class SyncPublicationStatusOut(BaseModel):
    publication_id: str
    platform: SocialPlatform
    publication_status: str
    provider_status: str | None = None
    reason: str | None = None
    checked_at: datetime
    checked_at_ist: str | None = None
    deleted_at: datetime | None = None
    deleted_at_ist: str | None = None
    deletion_source: str | None = None
    external_post_url: str | None = None
