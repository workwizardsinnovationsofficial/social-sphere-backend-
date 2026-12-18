import asyncio
import inspect
from datetime import UTC, datetime, timedelta
from typing import Any

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.constants import PLATFORM_CAPABILITIES, ErrorCode
from app.core.database import Collections, to_object_id
from app.core.exceptions import (
    RateLimitException,
    UnsupportedFeatureException,
    ValidationException,
)
from app.core.logging import get_logger
from app.core.permissions import assert_resource_owner
from app.core.redis import RedisManager
from app.enums.post import AnalyticsSyncStatus, PublicationStatus, PublishJobStatus
from app.enums.social import ConnectionStatus, SocialPlatform
from app.integrations.base import AnalyticsOutcome
from app.integrations.instagram.adapter import InstagramAdapter
from app.integrations.registry import get_social_adapter
from app.repositories.misc_repository import AnalyticsRepository, AnalyticsSnapshotRepository
from app.repositories.post_repository import PostRepository
from app.repositories.publishing_repository import PublishJobRepository
from app.repositories.social_repository import SocialAccountRepository
from app.schemas.analytics import (
    AudienceDemographicsOut,
    DeletePublicationOut,
    DemographicEntryOut,
    FollowerBreakdownOut,
    HistoryAnalyticsPreviewOut,
    HistoryMediaItemOut,
    HistoryPublicationOut,
    InsightsEngagementOut,
    InsightsOverviewOut,
    InsightsTrendsOut,
    InstagramCommentOut,
    InstagramCommentReplyOut,
    InstagramCommentsListOut,
    InstagramInsightsOut,
    InteractionsBreakdownOut,
    MetricAvailabilityOut,
    ProfileActivityOut,
    ReelPerformanceOut,
    SourceItemOut,
    StoryNavigationOut,
    SyncPublicationStatusOut,
    TrendPointOut,
    ViewsBreakdownOut,
)
from app.services.storage_service import R2StorageService
from app.services.token_service import TokenService
from app.utils.pagination import build_page_meta
from app.utils.time import (
    ensure_utc,
    format_date_display,
    format_datetime_display,
    format_time_display,
    utc_now,
)

logger = get_logger(__name__)

REFRESH_COOLDOWN_SECONDS = 60
DISCONNECTED_NOTICE = "Account disconnected. Reconnect this account to refresh insights."


def format_duration_ms(ms: int | None) -> str | None:
    """Convert milliseconds from Meta Reels insights into human-readable h/m/s string."""
    if ms is None or ms < 0:
        return None
    total_seconds = ms / 1000.0
    if total_seconds < 60:
        return f"{total_seconds:.1f}s" if total_seconds < 10 else f"{round(total_seconds)}s"
    mins_total, secs = divmod(round(total_seconds), 60)
    hours, mins = divmod(mins_total, 60)
    if hours > 0:
        return f"{hours}h {mins}m {secs}s"
    return f"{mins}m {secs}s"


def resolve_instagram_content_type(
    *,
    post_format: str | None,
    media_objects: list[dict[str, Any]],
    provider_media: dict[str, Any] | None = None,
) -> str:
    fmt = (post_format or "").lower().strip()
    if provider_media:
        prod = str(provider_media.get("media_product_type") or "").upper()
        mtype = str(provider_media.get("media_type") or "").upper()
        children = provider_media.get("children") or []
        if prod == "STORY" or fmt == "story":
            return "story"
        if prod == "REELS" or fmt == "reel" or (mtype == "VIDEO" and prod != "FEED"):
            return "reel"
        if mtype == "CAROUSEL_ALBUM" or len(children) > 0:
            return "carousel"
    if fmt == "story":
        return "story"
    if fmt == "reel":
        return "reel"
    if len(media_objects) >= 2:
        return "carousel"
    return "post"


def resolve_publication_content_type(
    *,
    platform: str | SocialPlatform,
    post_format: str | None = None,
    content_type: str | None = None,
    media_objects: list[dict[str, Any]] | None = None,
    provider_media: dict[str, Any] | None = None,
) -> str:
    plat = platform.value if isinstance(platform, SocialPlatform) else str(platform).lower().strip()
    items = media_objects or []
    if plat == SocialPlatform.INSTAGRAM.value:
        return resolve_instagram_content_type(
            post_format=post_format,
            media_objects=items,
            provider_media=provider_media,
        )
    if content_type and str(content_type).strip():
        return str(content_type).lower().strip()
    fmt = (post_format or "").lower().strip()
    has_video = any(m.get("media_type") == "video" for m in items)
    img_count = sum(1 for m in items if m.get("media_type") == "image")
    if plat == SocialPlatform.FACEBOOK.value:
        if fmt in ("text", "photo", "video", "reel", "story"):
            return fmt
        return "video" if has_video else ("photo" if img_count > 0 else "text")
    if plat == SocialPlatform.YOUTUBE.value:
        return "shorts" if fmt == "shorts" else "video"
    if plat == SocialPlatform.LINKEDIN.value:
        if fmt in ("text", "image", "carousel", "video", "document"):
            return fmt
        return "video" if has_video else ("carousel" if img_count >= 2 else ("image" if img_count == 1 else "text"))
    if plat == SocialPlatform.X.value:
        if fmt in ("text", "image", "video"):
            return fmt
        return "video" if has_video else ("image" if img_count > 0 else "text")
    if plat == SocialPlatform.PINTEREST.value:
        if fmt in ("image_pin", "video_pin"):
            return fmt
        return "video_pin" if has_video else "image_pin"
    if plat == SocialPlatform.WHATSAPP.value:
        if fmt in ("message", "text", "image", "video", "document", "audio", "template"):
            return fmt
        if any(m.get("media_type") == "document" for m in items):
            return "document"
        if any(m.get("media_type") == "audio" for m in items):
            return "audio"
        return "video" if has_video else ("image" if img_count > 0 else "text")
    if plat == SocialPlatform.TELEGRAM.value:
        if fmt in ("text", "image", "album", "video", "document", "audio", "animation"):
            return fmt
        if any(m.get("media_type") == "document" for m in items):
            return "document"
        if any(m.get("media_type") == "audio" for m in items):
            return "audio"
        if len(items) >= 2:
            return "album"
        return "video" if has_video else ("image" if img_count == 1 else "text")
    return fmt or "post"


def _build_whatsapp_details(
    *,
    job: dict[str, Any],
    acct: dict[str, Any] | None,
    snap: dict[str, Any],
    campaign_summary: dict[str, int] | None = None,
) -> dict[str, Any] | None:
    if str(job.get("platform") or "") != SocialPlatform.WHATSAPP.value:
        return None
    from app.integrations.whatsapp.adapter import mask_phone_number

    acct_meta = (acct or {}).get("metadata") or {}
    msg_status = str(
        job.get("whatsapp_message_status")
        or job.get("webhook_delivery_status")
        or ("failed" if job.get("status") == PublishJobStatus.FAILED.value else "accepted")
    ).lower()
    if job.get("status") in (PublishJobStatus.QUEUED.value, PublishJobStatus.PENDING.value):
        msg_status = "queued"
    elif job.get("status") in (PublishJobStatus.PROCESSING.value, PublishJobStatus.UPLOADING_MEDIA.value, PublishJobStatus.PUBLISHING.value):
        msg_status = "sending"

    recipient_masked = job.get("whatsapp_recipient_masked") or mask_phone_number(
        snap.get("recipient_phone")
    )
    sent_dt = ensure_utc(job.get("whatsapp_sent_at") or job.get("published_at") or job.get("completed_at"))
    delivered_dt = ensure_utc(job.get("whatsapp_delivered_at"))
    read_dt = ensure_utc(job.get("whatsapp_read_at"))
    failed_dt = ensure_utc(job.get("whatsapp_failed_at"))
    last_sync_dt = ensure_utc(job.get("webhook_delivery_updated_at") or job.get("updated_at"))

    return {
        "sender_business_name": (acct or {}).get("display_name") or snap.get("display_name") or "WhatsApp Business",
        "sender_phone": (acct or {}).get("username") or snap.get("username"),
        "phone_number_id": job.get("whatsapp_phone_number_id") or (acct or {}).get("platform_account_id") or snap.get("platform_account_id"),
        "waba_id": job.get("whatsapp_waba_id") or acct_meta.get("waba_id"),
        "recipient_masked": recipient_masked,
        "message_type": job.get("whatsapp_message_type") or ("template" if snap.get("template_name") else (snap.get("content_type") or "text")),
        "template_name": job.get("whatsapp_template_name") or snap.get("template_name"),
        "message_status": msg_status,
        "provider_message_id": job.get("external_post_id"),
        "accepted_at": sent_dt.isoformat() if sent_dt else None,
        "sent_at_ist": format_datetime_display(sent_dt) if sent_dt else None,
        "delivered_at": delivered_dt.isoformat() if delivered_dt else None,
        "delivered_at_ist": format_datetime_display(delivered_dt) if delivered_dt else None,
        "read_at": read_dt.isoformat() if read_dt else None,
        "read_at_ist": format_datetime_display(read_dt) if read_dt else None,
        "failed_at": failed_dt.isoformat() if failed_dt else None,
        "failed_reason": job.get("whatsapp_error_reason") or job.get("error_message"),
        "last_sync_ist": format_datetime_display(last_sync_dt) if last_sync_dt else None,
        "campaign_summary": campaign_summary,
    }


def _build_telegram_details(
    *,
    job: dict[str, Any],
    acct: dict[str, Any] | None,
    snap: dict[str, Any],
) -> dict[str, Any] | None:
    if str(job.get("platform") or "") != SocialPlatform.TELEGRAM.value:
        return None
    acct_meta = (acct or {}).get("metadata") or {}
    prov_ids = dict(job.get("provider_ids") or {})
    msg_ids = list(prov_ids.get("message_ids") or [])
    if not msg_ids and job.get("external_post_id"):
        msg_ids = [str(job["external_post_id"])]
    last_edit_dt = ensure_utc(job.get("provider_last_edited_at"))
    react_dt = ensure_utc(job.get("telegram_reactions_updated_at"))
    return {
        "chat_id": prov_ids.get("chat_id") or (acct or {}).get("platform_account_id") or snap.get("platform_account_id"),
        "chat_name": (acct or {}).get("display_name") or snap.get("display_name") or "Telegram",
        "chat_username": acct_meta.get("chat_username") or (acct or {}).get("username"),
        "chat_type": acct_meta.get("chat_type") or (acct or {}).get("account_type"),
        "message_id": job.get("external_post_id"),
        "message_ids": msg_ids,
        "message_link": job.get("external_post_url"),
        "parse_mode": snap.get("parse_mode") or "plain",
        "reactions": dict(job.get("telegram_reactions") or {}),
        "reactions_total": job.get("telegram_reactions_total"),
        "reactions_updated_ist": format_datetime_display(react_dt) if react_dt else None,
        "last_edited_ist": format_datetime_display(last_edit_dt) if last_edit_dt else None,
        "bot_api_limitation_note": (
            "Telegram Bot API does not expose historical post views, reach, impressions, watch time, or audience demographics."
        ),
    }


def _build_linkedin_details(
    *,
    job: dict[str, Any],
    acct: dict[str, Any] | None,
    snap: dict[str, Any],
    analytics_doc: dict[str, Any] | None,
    settings: Settings | None = None,
) -> dict[str, Any] | None:
    if str(job.get("platform") or "") != SocialPlatform.LINKEDIN.value:
        return None
    acct_type = str((acct or {}).get("account_type") or snap.get("account_type") or "linkedin_person")
    is_org = acct_type == "linkedin_organization"
    scopes = {str(s).strip() for s in ((acct or {}).get("scopes") or []) if str(s).strip()}
    cfg = settings or get_settings()
    has_member_analytics = (
        "r_member_postAnalytics" in scopes
        or bool(getattr(cfg, "LINKEDIN_ENABLE_MEMBER_ANALYTICS", False))
    )
    has_org_analytics = "r_organization_social" in scopes or not scopes
    analytics_supported = has_org_analytics if is_org else has_member_analytics
    return {
        "author_urn": (acct or {}).get("platform_account_id") or snap.get("platform_account_id"),
        "account_type": acct_type,
        "is_organization": is_org,
        "analytics_supported": analytics_supported,
        "required_scope": "r_organization_social" if is_org else "r_member_postAnalytics",
        "granted_scopes": sorted(scopes),
        "analytics_access_note": (
            "Organization Page analytics require Community Management API (r_organization_social)."
            if is_org
            else (
                "Personal profile analytics enabled via r_member_postAnalytics."
                if has_member_analytics
                else (
                    "Personal profile post analytics are not exposed by w_member_social alone; "
                    "approve r_member_postAnalytics in the LinkedIn Developer Portal, set "
                    "LINKEDIN_ENABLE_MEMBER_ANALYTICS=true, and reconnect your LinkedIn account."
                )
            )
        ),
        "unsupported_reason": (analytics_doc or {}).get("unsupported_reason"),
    }


def _derive_meta_status_fields(
    *,
    job: dict[str, Any],
    snap: dict[str, Any],
    analytics_doc: dict[str, Any] | None,
    effective_pub_stat: str,
    sync_stat: str,
    acct_disc: bool,
) -> tuple[str, str, datetime | None, str | None, str | None]:
    """Derive provider verification status, analytics permission status, deletion audit, and visibility."""
    prov_status = str(
        job.get("provider_status")
        or (
            PublicationStatus.STATUS_UNAVAILABLE.value
            if str(job.get("publication_status") or "") == PublicationStatus.PERMISSION_REQUIRED.value
            else effective_pub_stat
        )
    )
    perm_status = (
        "account_disconnected"
        if acct_disc
        else (
            "permission_required"
            if sync_stat == AnalyticsSyncStatus.PERMISSION_REQUIRED.value
            or bool((analytics_doc or {}).get("permission_required_flag"))
            else (
                "unsupported"
                if sync_stat == AnalyticsSyncStatus.UNSUPPORTED.value
                else (
                    "granted"
                    if sync_stat
                    in (AnalyticsSyncStatus.SYNCED.value, AnalyticsSyncStatus.PROCESSING.value)
                    else (job.get("analytics_permission_status") or "unknown")
                )
            )
        )
    )
    del_dt = ensure_utc(
        job.get("deleted_at")
        or job.get("deleted_from_provider_at")
        or job.get("deleted_locally_at")
    )
    del_source = job.get("deletion_source") or (
        "external"
        if effective_pub_stat == PublicationStatus.DELETED_EXTERNALLY.value
        else (
            "user"
            if effective_pub_stat == PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value
            or job.get("hidden_from_history")
            else None
        )
    )
    vis_raw = job.get("provider_visibility_status") or snap.get("visibility")
    vis_val = str(vis_raw) if vis_raw else None
    return prov_status, perm_status, del_dt, del_source, vis_val


def analytics_outcome_to_fields(
    outcome: AnalyticsOutcome,
    *,
    publication_id: ObjectId | None = None,
    post_format: str | None = None,
    content_type: str | None = None,
) -> dict[str, Any]:
    return {
        "publication_id": publication_id,
        "post_format": post_format,
        "content_type": content_type,
        "likes": outcome.likes,
        "comments": outcome.comments,
        "shares": outcome.shares,
        "saves": outcome.saves,
        "reposts": outcome.reposts,
        "views": outcome.views,
        "impressions": outcome.impressions,
        "reach": outcome.reach,
        "engagement": outcome.engagement,
        "total_interactions": outcome.total_interactions,
        "interactions_is_calculated": outcome.interactions_is_calculated,
        "interactions_included_metrics": outcome.interactions_included_metrics,
        "profile_visits": outcome.profile_visits,
        "follows": outcome.follows,
        "profile_activity": outcome.profile_activity,
        "profile_activity_breakdown": outcome.profile_activity_breakdown,
        "replies": outcome.replies,
        "exits": outcome.exits,
        "taps_forward": outcome.taps_forward,
        "taps_back": outcome.taps_back,
        "swipe_forward": outcome.swipe_forward,
        "navigation_total": outcome.navigation_total,
        "avg_watch_time_ms": outcome.avg_watch_time_ms,
        "total_watch_time_ms": outcome.total_watch_time_ms,
        "skip_rate": outcome.skip_rate,
        "replays": outcome.replays,
        "clicks": outcome.clicks,
        "pin_clicks": outcome.pin_clicks,
        "outbound_clicks": outcome.outbound_clicks,
        "subscribers_gained": outcome.subscribers_gained,
        "subscribers_lost": outcome.subscribers_lost,
        "estimated_minutes_watched": outcome.estimated_minutes_watched,
        "average_view_duration_seconds": outcome.average_view_duration_seconds,
        "average_view_percentage": outcome.average_view_percentage,
        "engaged_views": outcome.engaged_views,
        "video_3s_views": outcome.video_3s_views,
        "reactions_breakdown": outcome.reactions_breakdown,
        "daily_metrics": outcome.daily_metrics,
        "processing_delay_note": outcome.processing_delay_note,
        "views_breakdown": outcome.views_breakdown,
        "interactions_breakdown": outcome.interactions_breakdown,
        "top_sources_of_views": outcome.top_sources_of_views,
        "audience_demographics": outcome.audience_demographics,
        "metric_availability": outcome.metric_availability,
        "provider_media": outcome.provider_media,
        "provider_ids": outcome.provider_ids,
        "story_status": outcome.story_status,
        "data_source": outcome.data_source,
        "provider_api_version": outcome.provider_api_version,
        "permission_required_flag": bool(outcome.permission_required),
        "missing_permissions": list(outcome.permission_required or []),
        "data_freshness": (
            "processing"
            if (
                outcome.processing_delay_note
                and outcome.estimated_minutes_watched is None
                and (outcome.data_source or "").startswith("youtube")
            )
            else "fresh"
        ),
        "supported": outcome.supported,
        "unsupported_reason": outcome.unsupported_reason,
        "last_sync_error": outcome.unsupported_reason if not outcome.supported else None,
        "last_attempted_at": utc_now(),
    }


def _has_meaningful_cached_data(doc: dict[str, Any] | None) -> bool:
    if not doc or not doc.get("supported"):
        return False
    return any(
        doc.get(k) is not None
        for k in (
            "views",
            "impressions",
            "reach",
            "likes",
            "comments",
            "shares",
            "saves",
            "clicks",
            "replies",
            "total_interactions",
            "navigation_total",
            "estimated_minutes_watched",
        )
    )


def _derive_statuses(
    *,
    job: dict[str, Any],
    acct: dict[str, Any] | None,
    analytics_doc: dict[str, Any] | None,
    live_outcome: AnalyticsOutcome | None = None,
) -> tuple[bool, str | None, str, str]:
    """Compute (account_disconnected, disconnected_msg, publication_status, analytics_sync_status)."""
    acct_disconnected = acct is None or acct.get("status") != ConnectionStatus.CONNECTED.value
    disc_msg = DISCONNECTED_NOTICE if acct_disconnected else None

    stored_pub_status = str(job.get("publication_status") or "").strip()
    if stored_pub_status in (
        PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value,
        PublicationStatus.DELETED_EXTERNALLY.value,
    ):
        pub_status = stored_pub_status
    elif acct_disconnected:
        pub_status = PublicationStatus.ACCOUNT_DISCONNECTED.value
    elif stored_pub_status in (
        PublicationStatus.PUBLICATION_INACCESSIBLE.value,
        PublicationStatus.SYNCHRONIZATION_FAILED.value,
    ):
        pub_status = stored_pub_status
    else:
        # Never downgrade a successfully published post to PERMISSION_REQUIRED due to missing read/analytics scopes.
        pub_status = PublicationStatus.PUBLISHED.value

    if acct_disconnected:
        sync_status = AnalyticsSyncStatus.ACCOUNT_DISCONNECTED.value
    elif live_outcome is not None:
        if live_outcome.permission_required and not live_outcome.supported:
            sync_status = AnalyticsSyncStatus.PERMISSION_REQUIRED.value
        elif live_outcome.temporary_failure:
            sync_status = (
                AnalyticsSyncStatus.STALE.value
                if _has_meaningful_cached_data(analytics_doc)
                else AnalyticsSyncStatus.FAILED.value
            )
        elif live_outcome.processing_delay_note and live_outcome.estimated_minutes_watched is None:
            sync_status = AnalyticsSyncStatus.PROCESSING.value
        elif not live_outcome.supported:
            sync_status = (
                AnalyticsSyncStatus.STALE.value
                if _has_meaningful_cached_data(analytics_doc)
                else AnalyticsSyncStatus.UNAVAILABLE.value
            )
        else:
            sync_status = AnalyticsSyncStatus.SYNCED.value
    elif analytics_doc is None:
        caps = PLATFORM_CAPABILITIES.get(SocialPlatform(job["platform"]))
        sync_status = (
            AnalyticsSyncStatus.UNSUPPORTED.value
            if caps and not caps.supports_analytics
            else AnalyticsSyncStatus.NEVER_SYNCED.value
        )
    else:
        fresh = str(analytics_doc.get("data_freshness") or "")
        if fresh == "permission_required":
            sync_status = AnalyticsSyncStatus.PERMISSION_REQUIRED.value
        elif fresh == "processing":
            sync_status = AnalyticsSyncStatus.PROCESSING.value
        elif fresh in ("stale_cached", "expired_snapshot"):
            sync_status = AnalyticsSyncStatus.STALE.value
        elif fresh in ("unavailable", "expired_no_snapshot") or not analytics_doc.get("supported"):
            sync_status = AnalyticsSyncStatus.UNAVAILABLE.value
        else:
            sync_status = AnalyticsSyncStatus.SYNCED.value

    return acct_disconnected, disc_msg, pub_status, sync_status


def _follower_breakdown_out(
    raw: dict[str, Any] | None,
    availability: dict[str, Any] | None,
    *,
    key: str,
    total_metric: int | None,
) -> FollowerBreakdownOut:
    avail_entry = (availability or {}).get(key) or {}
    if not raw or not isinstance(raw, dict):
        return FollowerBreakdownOut(
            supported=False,
            followers=None,
            non_followers=None,
            followers_pct=None,
            non_followers_pct=None,
            reason=avail_entry.get("reason")
            or "Follower breakdown is not available for this publication.",
        )

    fol = raw.get("followers")
    non_fol = raw.get("non_followers")
    if fol is None and non_fol is None:
        return FollowerBreakdownOut(
            supported=False,
            reason="Follower breakdown is not available for this publication.",
        )
    fol_int = int(fol or 0)
    non_fol_int = int(non_fol or 0)
    denom = fol_int + non_fol_int
    if denom <= 0 or (total_metric is not None and total_metric <= 0):
        # Never fabricate 100% non-followers when total is zero
        return FollowerBreakdownOut(
            supported=True,
            followers=fol_int,
            non_followers=non_fol_int,
            followers_pct=None,
            non_followers_pct=None,
            reason=None,
        )
    f_pct = round((fol_int / denom) * 100.0, 1)
    nf_pct = round(100.0 - f_pct, 1)
    return FollowerBreakdownOut(
        supported=True,
        followers=fol_int,
        non_followers=non_fol_int,
        followers_pct=f_pct,
        non_followers_pct=nf_pct,
        reason=None,
    )


class InstagramAnalyticsService:
    """Account-isolated publishing history, real Graph v22 Instagram insights, snapshots, and comments."""

    def __init__(
        self,
        db: AsyncDatabase,
        redis_mgr: RedisManager,
        settings: Settings | None = None,
    ) -> None:
        self.db = db
        self.redis_mgr = redis_mgr
        self.settings = settings or get_settings()
        self.posts = PostRepository(db)
        self.accounts = SocialAccountRepository(db)
        self.jobs = PublishJobRepository(db)
        self.analytics = AnalyticsRepository(db)
        self.snapshots = AnalyticsSnapshotRepository(db)
        self.storage = R2StorageService(self.settings)
        self.token_service = TokenService(redis_mgr=redis_mgr, settings=self.settings)

    async def _resolve_publication(
        self, user_id: ObjectId, publication_id: str
    ) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
        pub_oid = to_object_id(publication_id, field_name="publication_id")
        job = await self.jobs.col.find_one({"_id": pub_oid, "user_id": user_id})
        checked_job = assert_resource_owner(
            job, user_id, not_found_message="Publication record not found."
        )
        post = await self.posts.col.find_one(
            {"_id": checked_job["post_id"], "user_id": user_id}
        )
        account = await self.accounts.col.find_one(
            {"_id": checked_job["social_account_id"], "user_id": user_id}
        )
        return checked_job, post, account

    async def _build_media_items(
        self,
        *,
        user_id: ObjectId,
        snapshot: dict[str, Any],
        analytics_doc: dict[str, Any] | None,
        media_by_id: dict[str, dict[str, Any]] | None = None,
    ) -> list[HistoryMediaItemOut]:
        snap_objs = snapshot.get("media_objects") or []
        if media_by_id is None:
            media_ids = [
                to_object_id(obj["id"], field_name="media_id")
                for obj in snap_objs
                if obj.get("id") and ObjectId.is_valid(str(obj["id"]))
            ]
            media_docs = (
                await self.db[Collections.MEDIA]
                .find({"_id": {"$in": media_ids}, "user_id": user_id})
                .to_list(length=20)
                if media_ids
                else []
            )
            media_by_id = {str(d["_id"]): d for d in media_docs}
        provider_media = (analytics_doc or {}).get("provider_media") or {}
        prov_children = provider_media.get("children") or []

        items: list[HistoryMediaItemOut] = []
        for idx, obj in enumerate(snap_objs):
            mid = str(obj.get("id") or "")
            doc = media_by_id.get(mid)
            published_key = obj.get("object_key") or (doc.get("object_key") if doc else None)
            original_key = (
                obj.get("original_object_key")
                or (doc.get("object_key") if doc else None)
                or published_key
            )
            thumb_key = obj.get("thumbnail_key") or (doc.get("thumbnail_key") if doc else None)
            preview_key = published_key if obj.get("variant_kind") == "edited_variant" else (original_key or published_key)
            preview_url: str | None = None
            original_url: str | None = None
            published_url: str | None = None
            thumb_url: str | None = None
            if self.storage.is_configured():
                if preview_key:
                    try:
                        preview_url = self.storage.create_presigned_get_url_sync(
                            object_key=str(preview_key)
                        )
                    except Exception as exc:
                        logger.warning("history_media_preview_presign_failed", error=str(exc))
                        preview_url = None
                if original_key:
                    try:
                        original_url = (
                            preview_url
                            if str(original_key) == str(preview_key)
                            else self.storage.create_presigned_get_url_sync(
                                object_key=str(original_key)
                            )
                        )
                    except Exception as exc:
                        logger.warning("history_media_original_presign_failed", error=str(exc))
                if published_key:
                    published_url = (
                        preview_url
                        if str(published_key) == str(preview_key)
                        else (
                            original_url
                            if str(published_key) == str(original_key)
                            else self.storage.create_presigned_get_url_sync(
                                object_key=str(published_key)
                            )
                        )
                    )
                if thumb_key:
                    try:
                        thumb_url = self.storage.create_presigned_get_url_sync(
                            object_key=str(thumb_key)
                        )
                    except Exception as exc:
                        logger.warning("history_media_thumb_presign_failed", error=str(exc))
                        thumb_url = None

            prov_url: str | None = None
            if prov_children and idx < len(prov_children):
                prov_url = prov_children[idx].get("media_url") or prov_children[idx].get("thumbnail_url")
            elif idx == 0:
                prov_url = provider_media.get("media_url") or provider_media.get("thumbnail_url")

            items.append(
                HistoryMediaItemOut(
                    id=mid or None,
                    media_type=str(obj.get("media_type") or (doc.get("media_type") if doc else "image")),
                    mime_type=obj.get("mime_type") or (doc.get("mime_type") if doc else None),
                    filename=obj.get("filename") or (doc.get("filename") if doc else None),
                    preview_url=preview_url,
                    original_url=original_url,
                    published_url=published_url,
                    thumbnail_url=thumb_url or preview_url,
                    provider_url=prov_url,
                    variant_kind=str(obj.get("variant_kind") or "original"),
                    is_archived=bool(preview_url or original_url),
                    width=obj.get("width") or (doc.get("width") if doc else None),
                    height=obj.get("height") or (doc.get("height") if doc else None),
                    duration_seconds=obj.get("duration_seconds") or (doc.get("duration_seconds") if doc else None),
                    file_size_bytes=obj.get("file_size_bytes") or (doc.get("file_size_bytes") if doc else None),
                )
            )
        return items

    async def list_history_publications(
        self,
        user_id: ObjectId,
        *,
        page: int = 1,
        page_size: int = 20,
        platform: SocialPlatform | None = None,
        account_id: str | None = None,
        content_type: str | None = None,
        status: str | None = None,
        media_type: str | None = None,
        date_range: str | None = None,
        search: str | None = None,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {"user_id": user_id, "hidden_from_history": {"$ne": True}}
        if platform is not None:
            query["platform"] = platform.value
        if account_id and ObjectId.is_valid(account_id):
            query["social_account_id"] = to_object_id(account_id, field_name="account_id")
        if content_type and content_type != "all":
            ct_clean = content_type.strip().lower()
            query["$and"] = query.get("$and", []) + [
                {"$or": [{"content_type": ct_clean}, {"post_format": ct_clean}, {"snapshot.content_type": ct_clean}]}
            ]
        if status and status != "all":
            if status == "queued":
                query["status"] = {
                    "$in": [
                        PublishJobStatus.PENDING.value,
                        PublishJobStatus.QUEUED.value,
                        PublishJobStatus.PROCESSING.value,
                        PublishJobStatus.UPLOADING_MEDIA.value,
                        PublishJobStatus.PUBLISHING.value,
                        PublishJobStatus.RETRYING.value,
                    ]
                }
            else:
                query["status"] = status
        if media_type and media_type != "all":
            if media_type == "text":
                query["snapshot.media_objects"] = {"$size": 0}
            elif media_type in ("image", "video"):
                query["snapshot.media_objects.media_type"] = media_type
        if date_range and date_range != "all":
            days_map = {"24h": 1.5, "7d": 7.0, "30d": 30.0}
            days = days_map.get(date_range)
            if days:
                query["created_at"] = {"$gte": utc_now() - timedelta(days=days)}
        if search and search.strip():
            escaped = search.strip()
            query["$or"] = [
                {"snapshot.caption": {"$regex": escaped, "$options": "i"}},
                {"snapshot.username": {"$regex": escaped, "$options": "i"}},
                {"external_post_url": {"$regex": escaped, "$options": "i"}},
                {"error_message": {"$regex": escaped, "$options": "i"}},
            ]

        total = await self.jobs.col.count_documents(query)
        skip = (page - 1) * page_size
        jobs = (
            await self.jobs.col.find(query)
            .sort([("completed_at", -1), ("created_at", -1)])
            .skip(skip)
            .limit(page_size)
            .to_list(length=page_size)
        )

        acct_ids = list({j["social_account_id"] for j in jobs})
        post_ids = list({j["post_id"] for j in jobs})
        ext_ids = [str(j["external_post_id"]) for j in jobs if j.get("external_post_id")]

        accts = (
            await self.accounts.col.find(
                {"_id": {"$in": acct_ids}, "user_id": user_id}
            ).to_list(length=100)
            if acct_ids
            else []
        )
        acct_map = {a["_id"]: a for a in accts}
        posts = (
            await self.posts.col.find(
                {"_id": {"$in": post_ids}, "user_id": user_id}
            ).to_list(length=100)
            if post_ids
            else []
        )
        post_map = {p["_id"]: p for p in posts}

        analytics_docs = (
            await self.analytics.col.find(
                {
                    "user_id": user_id,
                    "social_account_id": {"$in": acct_ids},
                    "external_post_id": {"$in": ext_ids},
                }
            ).to_list(length=200)
            if acct_ids and ext_ids
            else []
        )
        # Strict composite key (social_account_id, external_post_id) — never mix accounts!
        analytics_map = {
            (str(d["social_account_id"]), str(d["external_post_id"])): d
            for d in analytics_docs
        }

        all_media_ids = list(
            {
                to_object_id(m["id"], field_name="media_id")
                for j in jobs
                for m in ((j.get("snapshot") or {}).get("media_objects") or [])
                if m.get("id") and ObjectId.is_valid(str(m["id"]))
            }
        )
        all_media_docs = (
            await self.db[Collections.MEDIA]
            .find({"_id": {"$in": all_media_ids}, "user_id": user_id})
            .to_list(length=500)
            if all_media_ids
            else []
        )
        media_by_id = {str(d["_id"]): d for d in all_media_docs}

        items: list[dict[str, Any]] = []
        for job in jobs:
            snap = job.get("snapshot") or {}
            acct = acct_map.get(job["social_account_id"])
            post = post_map.get(job["post_id"])
            ext_id = job.get("external_post_id")
            a_doc = (
                analytics_map.get((str(job["social_account_id"]), str(ext_id)))
                if ext_id
                else None
            )
            media_items = await self._build_media_items(
                user_id=user_id,
                snapshot=snap,
                analytics_doc=a_doc,
                media_by_id=media_by_id,
            )
            pub_ts = ensure_utc(
                job.get("published_at")
                or job.get("completed_at")
                or job.get("started_at")
                or job["created_at"]
            )
            pub_display = format_display_payload_safe(pub_ts)
            content_type = resolve_publication_content_type(
                platform=job["platform"],
                post_format=snap.get("post_format"),
                content_type=job.get("content_type") or snap.get("content_type"),
                media_objects=snap.get("media_objects") or [],
                provider_media=(a_doc or {}).get("provider_media"),
            )
            status_val = str(job.get("status") or "")
            is_published = status_val == PublishJobStatus.PUBLISHED.value and bool(ext_id)
            story_status = (a_doc or {}).get("story_status")
            if content_type == "story" and story_status is None and pub_ts is not None:
                story_status = "expired" if (utc_now() - pub_ts) >= timedelta(hours=24) else "active"

            eligible = is_published
            ineligible_reason = None
            if not is_published:
                ineligible_reason = (
                    f"Insights require a published post ({status_val})."
                )

            preview_summary = None
            if a_doc:
                preview_summary = HistoryAnalyticsPreviewOut(
                    views=a_doc.get("views"),
                    reach=a_doc.get("reach"),
                    impressions=a_doc.get("impressions"),
                    likes=a_doc.get("likes"),
                    comments=a_doc.get("comments"),
                    shares=a_doc.get("shares"),
                    saves=a_doc.get("saves"),
                    clicks=a_doc.get("clicks"),
                    total_interactions=(
                        a_doc.get("total_interactions")
                        if a_doc.get("total_interactions") is not None
                        else a_doc.get("engagement")
                    ),
                    replies=a_doc.get("replies"),
                    synced_at=a_doc.get("synced_at"),
                    last_attempted_at=a_doc.get("last_attempted_at"),
                    story_status=story_status,
                    data_freshness=a_doc.get("data_freshness") or ("fresh" if a_doc.get("supported") else "stale"),
                )

            acct_disc, disc_msg, pub_stat, sync_stat = _derive_statuses(
                job=job, acct=acct, analytics_doc=a_doc
            )
            effective_pub_stat = (
                pub_stat
                if is_published
                or pub_stat
                in (
                    PublicationStatus.DELETED_EXTERNALLY.value,
                    PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value,
                )
                else status_val
            )
            prov_status, perm_status, del_dt, del_source, vis_val = _derive_meta_status_fields(
                job=job,
                snap=snap,
                analytics_doc=a_doc,
                effective_pub_stat=effective_pub_stat,
                sync_stat=sync_stat,
                acct_disc=acct_disc,
            )
            plat_enum = SocialPlatform(job["platform"])
            caps = PLATFORM_CAPABILITIES.get(plat_enum)

            out = HistoryPublicationOut(
                id=str(job["_id"]),
                publication_id=str(job["_id"]),
                post_id=str(job["post_id"]),
                variant_id=str(job["variant_id"]),
                operation_id=str(job["operation_id"]),
                social_account_id=str(job["social_account_id"]),
                platform=plat_enum,
                account_username=(acct or {}).get("username") or snap.get("username"),
                account_display_name=(acct or {}).get("display_name") or snap.get("display_name"),
                account_profile_image_url=(acct or {}).get("profile_image_url"),
                account_status=(acct or {}).get("status") or ConnectionStatus.DISCONNECTED.value,
                account_disconnected=acct_disc,
                disconnected_message=disc_msg,
                content_type=content_type,
                post_format=snap.get("post_format"),
                status=status_val,
                publication_status=effective_pub_stat,
                provider_status=prov_status,
                publication_status_reason=job.get("publication_status_reason"),
                publication_status_checked_at=job.get("publication_status_checked_at"),
                analytics_sync_status=sync_stat,
                analytics_permission_status=perm_status,
                visibility=vis_val,
                deleted_at=del_dt,
                deleted_at_ist=format_datetime_display(del_dt) if del_dt else None,
                deletion_source=del_source,
                deletion_supported=bool(caps and caps.supports_delete),
                external_post_id=ext_id,
                creation_id=job.get("creation_id"),
                external_post_url=job.get("external_post_url"),
                caption=str(snap.get("caption") or (post or {}).get("description") or ""),
                media_items=media_items,
                first_comment_status=job.get("first_comment_status"),
                first_comment_error=job.get("first_comment_error"),
                comment_control_status=job.get("comment_control_status"),
                comment_control_error=job.get("comment_control_error"),
                error_code=job.get("error_code"),
                error_message=job.get("error_message"),
                attempt_count=int(job.get("attempt_count") or 0),
                insights_eligible=eligible,
                insights_ineligible_reason=ineligible_reason,
                story_status=story_status,
                requested_at=job.get("requested_at") or job.get("created_at"),
                upload_started_at=job.get("upload_started_at"),
                upload_completed_at=job.get("upload_completed_at"),
                upload_progress_pct=job.get("upload_progress_pct"),
                processing_stage=job.get("processing_stage"),
                status_message=job.get("status_message"),
                provider_upload_status=job.get("provider_upload_status"),
                provider_processing_status=job.get("provider_processing_status"),
                provider_visibility_status=job.get("provider_visibility_status"),
                published_at=pub_ts,
                published_date_ist=pub_display["date"] if pub_display else None,
                published_time_ist=pub_display["time"] if pub_display else None,
                last_successful_sync_at=(a_doc or {}).get("synced_at") or job.get("analytics_last_synced_at"),
                last_attempted_sync_at=(a_doc or {}).get("last_attempted_at") or job.get("analytics_last_attempted_at"),
                created_at=job["created_at"],
                updated_at=job["updated_at"],
                analytics_preview=preview_summary,
                provider_ids=dict(job.get("provider_ids") or {}),
                whatsapp_details=_build_whatsapp_details(job=job, acct=acct, snap=snap),
                telegram_details=_build_telegram_details(job=job, acct=acct, snap=snap),
                linkedin_details=_build_linkedin_details(job=job, acct=acct, snap=snap, analytics_doc=a_doc, settings=self.settings),
            )
            items.append(out.model_dump(mode="json"))

        return {
            "items": items,
            "pagination": build_page_meta(page=page, page_size=page_size, total=total).model_dump(),
        }

    async def get_publication_detail(
        self, user_id: ObjectId, publication_id: str
    ) -> HistoryPublicationOut:
        job, post, acct = await self._resolve_publication(user_id, publication_id)
        snap = job.get("snapshot") or {}
        ext_id = job.get("external_post_id")
        a_doc = (
            await self.analytics.col.find_one(
                {
                    "user_id": user_id,
                    "social_account_id": job["social_account_id"],
                    "external_post_id": str(ext_id),
                }
            )
            if ext_id
            else None
        )
        media_items = await self._build_media_items(
            user_id=user_id, snapshot=snap, analytics_doc=a_doc
        )
        pub_ts = ensure_utc(
            job.get("published_at")
            or job.get("completed_at")
            or job.get("started_at")
            or job["created_at"]
        )
        pub_display = format_display_payload_safe(pub_ts)
        content_type = resolve_publication_content_type(
            platform=job["platform"],
            post_format=snap.get("post_format"),
            content_type=job.get("content_type") or snap.get("content_type"),
            media_objects=snap.get("media_objects") or [],
            provider_media=(a_doc or {}).get("provider_media"),
        )
        status_val = str(job.get("status") or "")
        is_published = status_val == PublishJobStatus.PUBLISHED.value and bool(ext_id)
        story_status = (a_doc or {}).get("story_status")
        if content_type == "story" and story_status is None and pub_ts is not None:
            story_status = "expired" if (utc_now() - pub_ts) >= timedelta(hours=24) else "active"

        acct_disc, disc_msg, pub_stat, sync_stat = _derive_statuses(
            job=job, acct=acct, analytics_doc=a_doc
        )
        plat_enum = SocialPlatform(job["platform"])
        caps = PLATFORM_CAPABILITIES.get(plat_enum)
        effective_pub_stat = (
            pub_stat
            if is_published
            or pub_stat
            in (
                PublicationStatus.DELETED_EXTERNALLY.value,
                PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value,
            )
            else status_val
        )
        prov_status, perm_status, del_dt, del_source, vis_val = _derive_meta_status_fields(
            job=job,
            snap=snap,
            analytics_doc=a_doc,
            effective_pub_stat=effective_pub_stat,
            sync_stat=sync_stat,
            acct_disc=acct_disc,
        )

        return HistoryPublicationOut(
            id=str(job["_id"]),
            publication_id=str(job["_id"]),
            post_id=str(job["post_id"]),
            variant_id=str(job["variant_id"]),
            operation_id=str(job["operation_id"]),
            social_account_id=str(job["social_account_id"]),
            platform=plat_enum,
            account_username=(acct or {}).get("username") or snap.get("username"),
            account_display_name=(acct or {}).get("display_name") or snap.get("display_name"),
            account_profile_image_url=(acct or {}).get("profile_image_url"),
            account_status=(acct or {}).get("status") or ConnectionStatus.DISCONNECTED.value,
            account_disconnected=acct_disc,
            disconnected_message=disc_msg,
            content_type=content_type,
            post_format=snap.get("post_format"),
            status=status_val,
            publication_status=effective_pub_stat,
            provider_status=prov_status,
            publication_status_reason=job.get("publication_status_reason"),
            publication_status_checked_at=job.get("publication_status_checked_at"),
            analytics_sync_status=sync_stat,
            analytics_permission_status=perm_status,
            visibility=vis_val,
            deleted_at=del_dt,
            deleted_at_ist=format_datetime_display(del_dt) if del_dt else None,
            deletion_source=del_source,
            deletion_supported=bool(caps and caps.supports_delete),
            external_post_id=ext_id,
            creation_id=job.get("creation_id"),
            external_post_url=job.get("external_post_url"),
            caption=str(snap.get("caption") or (post or {}).get("description") or ""),
            media_items=media_items,
            first_comment_status=job.get("first_comment_status"),
            first_comment_error=job.get("first_comment_error"),
            comment_control_status=job.get("comment_control_status"),
            comment_control_error=job.get("comment_control_error"),
            error_code=job.get("error_code"),
            error_message=job.get("error_message"),
            attempt_count=int(job.get("attempt_count") or 0),
            insights_eligible=is_published,
            insights_ineligible_reason=(
                None if is_published else f"Insights require a published post ({status_val})."
            ),
            story_status=story_status,
            requested_at=job.get("requested_at") or job.get("created_at"),
            upload_started_at=job.get("upload_started_at"),
            upload_completed_at=job.get("upload_completed_at"),
            upload_progress_pct=job.get("upload_progress_pct"),
            processing_stage=job.get("processing_stage"),
            status_message=job.get("status_message"),
            provider_upload_status=job.get("provider_upload_status"),
            provider_processing_status=job.get("provider_processing_status"),
            provider_visibility_status=job.get("provider_visibility_status"),
            published_at=pub_ts,
            published_date_ist=pub_display["date"] if pub_display else None,
            published_time_ist=pub_display["time"] if pub_display else None,
            last_successful_sync_at=(a_doc or {}).get("synced_at") or job.get("analytics_last_synced_at"),
            last_attempted_sync_at=(a_doc or {}).get("last_attempted_at") or job.get("analytics_last_attempted_at"),
            created_at=job["created_at"],
            updated_at=job["updated_at"],
            analytics_preview=(
                HistoryAnalyticsPreviewOut(
                    views=a_doc.get("views"),
                    reach=a_doc.get("reach"),
                    impressions=a_doc.get("impressions"),
                    likes=a_doc.get("likes"),
                    comments=a_doc.get("comments"),
                    shares=a_doc.get("shares"),
                    saves=a_doc.get("saves"),
                    clicks=a_doc.get("clicks"),
                    total_interactions=(
                        a_doc.get("total_interactions")
                        if a_doc.get("total_interactions") is not None
                        else a_doc.get("engagement")
                    ),
                    replies=a_doc.get("replies"),
                    synced_at=a_doc.get("synced_at"),
                    last_attempted_at=a_doc.get("last_attempted_at"),
                    story_status=story_status,
                    data_freshness=a_doc.get("data_freshness"),
                )
                if a_doc
                else None
            ),
            provider_ids=dict(job.get("provider_ids") or {}),
            whatsapp_details=_build_whatsapp_details(job=job, acct=acct, snap=snap),
            telegram_details=_build_telegram_details(job=job, acct=acct, snap=snap),
            linkedin_details=_build_linkedin_details(
                job=job, acct=acct, snap=snap, analytics_doc=a_doc, settings=self.settings
            ),
        )

    async def _sync_account_scopes_from_outcome(
        self,
        *,
        user_id: ObjectId,
        account: dict[str, Any],
        verified_scopes: list[str],
    ) -> None:
        cleaned = list(dict.fromkeys(str(s).strip() for s in verified_scopes if str(s).strip()))
        if not cleaned:
            return
        existing_scopes = [str(s) for s in (account.get("scopes") or [])]
        has_insights = any(
            s in cleaned for s in ("instagram_manage_insights", "instagram_business_manage_insights")
        )
        now = utc_now()
        if cleaned != existing_scopes:
            meta = dict(account.get("metadata") or {})
            meta["insights_permission_granted"] = has_insights
            await self.db[Collections.SOCIAL_ACCOUNTS].update_one(
                {"_id": account["_id"], "user_id": user_id},
                {
                    "$set": {
                        "scopes": cleaned,
                        "metadata": meta,
                        "last_validated_at": now,
                        "updated_at": now,
                    }
                },
            )
            await self.db[Collections.OAUTH_CONNECTIONS].update_one(
                {"social_account_id": account["_id"], "user_id": user_id, "revoked_at": None},
                {"$set": {"scopes": cleaned, "updated_at": now}},
            )
            account["scopes"] = cleaned
            account["metadata"] = meta
            await self.redis_mgr.invalidate_user_cache(str(user_id))

    async def sync_single_publication(
        self,
        *,
        user_id: ObjectId,
        job: dict[str, Any],
        account: dict[str, Any] | None,
        enforce_cooldown: bool = False,
    ) -> tuple[dict[str, Any] | None, AnalyticsOutcome | None, str | None]:
        """Synchronize live analytics for one published job, preserving expired Story / failure snapshots."""
        pub_id = job["_id"]
        ext_id = job.get("external_post_id")
        if job.get("status") != PublishJobStatus.PUBLISHED.value or not ext_id:
            raise ValidationException(
                message="Analytics are only available for successfully published content.",
                code=ErrorCode.VALIDATION_ERROR,
            )
        if account is None or account.get("status") != ConnectionStatus.CONNECTED.value:
            existing = await self.analytics.col.find_one(
                {
                    "user_id": user_id,
                    "social_account_id": job["social_account_id"],
                    "external_post_id": str(ext_id),
                }
            )
            return (
                existing,
                AnalyticsOutcome(
                    supported=False,
                    error_code="ACCOUNT_DISCONNECTED",
                    unsupported_reason=DISCONNECTED_NOTICE,
                    preserve_cached_on_failure=True,
                ),
                DISCONNECTED_NOTICE,
            )

        cooldown_key = f"analytics_refresh:{user_id}:{pub_id}"
        if enforce_cooldown:
            r_client = self.redis_mgr.get_async_client()
            ttl = await r_client.ttl(cooldown_key)
            if ttl and int(ttl) > 0:
                raise RateLimitException(
                    message=f"Insights were recently refreshed. Wait {int(ttl)}s before refreshing again.",
                    retry_after=int(ttl),
                )

        snap = job.get("snapshot") or {}
        pub_ts = ensure_utc(job.get("completed_at") or job.get("started_at") or job["created_at"])

        try:
            access_token = await self.token_service.get_valid_access_token_async(
                self.db, user_id=user_id, account=account
            )
        except Exception as exc:
            existing = await self.analytics.col.find_one(
                {
                    "user_id": user_id,
                    "social_account_id": account["_id"],
                    "external_post_id": str(ext_id),
                }
            )
            plat_str = str(job.get("platform") or "").upper()
            plat_label = str(job.get("platform") or "Social").title()
            reason = f"{plat_label} access token could not be verified ({exc}). Reconnect account."
            req_perms = (
                ["instagram_manage_insights"]
                if job.get("platform") == SocialPlatform.INSTAGRAM.value
                else []
            )
            return (
                existing,
                AnalyticsOutcome(
                    supported=False,
                    error_code=f"{plat_str}_TOKEN_EXPIRED" if plat_str else "TOKEN_EXPIRED",
                    permission_required=req_perms,
                    unsupported_reason=reason,
                    preserve_cached_on_failure=True,
                ),
                reason,
            )

        if job["platform"] == SocialPlatform.INSTAGRAM.value:
            ig_adapter = InstagramAdapter(self.settings)
            outcome = await ig_adapter.fetch_detailed_media_insights(
                access_token=access_token,
                account=account,
                external_post_id=str(ext_id),
                post_format=snap.get("post_format"),
                published_at=pub_ts,
                include_audience=True,
            )
        else:
            adapter = get_social_adapter(job["platform"], settings=self.settings)
            sig = inspect.signature(adapter.fetch_analytics)
            pre_resolved_ct = resolve_publication_content_type(
                platform=job["platform"],
                post_format=snap.get("post_format"),
                content_type=job.get("content_type") or snap.get("content_type"),
                media_objects=snap.get("media_objects") or [],
            )
            fetch_kwargs: dict[str, Any] = {
                "access_token": access_token,
                "account": account,
                "external_post_id": str(ext_id),
            }
            if "post_format" in sig.parameters:
                fetch_kwargs["post_format"] = snap.get("post_format")
            if "content_type" in sig.parameters:
                fetch_kwargs["content_type"] = pre_resolved_ct
            if "provider_ids" in sig.parameters:
                fetch_kwargs["provider_ids"] = job.get("provider_ids") or {}
            if "media_objects" in sig.parameters:
                fetch_kwargs["media_objects"] = snap.get("media_objects") or []
            if "published_at" in sig.parameters:
                fetch_kwargs["published_at"] = pub_ts
            outcome = await adapter.fetch_analytics(**fetch_kwargs)

        if outcome.verified_scopes:
            await self._sync_account_scopes_from_outcome(
                user_id=user_id,
                account=account,
                verified_scopes=outcome.verified_scopes,
            )

        existing = await self.analytics.col.find_one(
            {
                "user_id": user_id,
                "social_account_id": account["_id"],
                "external_post_id": str(ext_id),
            }
        )
        content_type = resolve_publication_content_type(
            platform=job["platform"],
            post_format=snap.get("post_format"),
            content_type=job.get("content_type") or snap.get("content_type"),
            media_objects=snap.get("media_objects") or [],
            provider_media=outcome.provider_media,
        )

        sync_attempt_now = utc_now()
        job_patch: dict[str, Any] = {
            "analytics_last_attempted_at": sync_attempt_now,
            "updated_at": sync_attempt_now,
        }
        if outcome.provider_ids:
            merged_pids = {**(job.get("provider_ids") or {}), **outcome.provider_ids}
            if merged_pids != (job.get("provider_ids") or {}):
                job_patch["provider_ids"] = merged_pids
        if outcome.external_post_deleted:
            job_patch.update(
                {
                    "publication_status": PublicationStatus.DELETED_EXTERNALLY.value,
                    "provider_status": PublicationStatus.DELETED_EXTERNALLY.value,
                    "publication_status_checked_at": sync_attempt_now,
                    "publication_status_reason": outcome.unsupported_reason,
                    "deleted_from_provider_at": job.get("deleted_from_provider_at") or sync_attempt_now,
                    "deleted_at": job.get("deleted_at") or job.get("deleted_from_provider_at") or sync_attempt_now,
                    "deletion_source": "external",
                }
            )
        elif outcome.supported:
            job_patch.update(
                {
                    "publication_status": PublicationStatus.PUBLISHED.value,
                    "provider_status": PublicationStatus.PUBLISHED.value,
                    "publication_status_checked_at": sync_attempt_now,
                    "publication_status_reason": None,
                    "analytics_permission_status": "granted",
                    "analytics_sync_status": (
                        AnalyticsSyncStatus.PROCESSING.value
                        if (
                            outcome.processing_delay_note
                            and outcome.estimated_minutes_watched is None
                            and str(outcome.data_source or "").startswith("youtube")
                        )
                        else AnalyticsSyncStatus.SYNCED.value
                    ),
                    "analytics_last_synced_at": sync_attempt_now,
                }
            )
        elif outcome.permission_required:
            job_patch["analytics_sync_status"] = AnalyticsSyncStatus.PERMISSION_REQUIRED.value
            job_patch["analytics_permission_status"] = "permission_required"
            if str(job.get("publication_status") or "") == PublicationStatus.PERMISSION_REQUIRED.value:
                job_patch["publication_status"] = PublicationStatus.PUBLISHED.value
        elif outcome.temporary_failure:
            job_patch["analytics_sync_status"] = (
                AnalyticsSyncStatus.STALE.value
                if _has_meaningful_cached_data(existing)
                else AnalyticsSyncStatus.FAILED.value
            )
        await self.jobs.col.update_one({"_id": pub_id}, {"$set": job_patch})
        job.update(job_patch)

        # Only enforce 60s refresh cooldown when insights succeeded or expired snapshot was preserved;
        # failed permission/provider syncs must remain immediately retryable.
        r_client = self.redis_mgr.get_async_client()
        if enforce_cooldown:
            if outcome.supported or (
                outcome.story_status == "expired" and _has_meaningful_cached_data(existing)
            ):
                await r_client.set(cooldown_key, "1", ex=REFRESH_COOLDOWN_SECONDS)
            else:
                await r_client.delete(cooldown_key)

        # Backfill permalink on PublishJob cleanly if Graph returned it
        prov_permalink = (outcome.provider_media or {}).get("permalink")
        if prov_permalink and not job.get("external_post_url"):
            await self.jobs.col.update_one(
                {"_id": pub_id},
                {"$set": {"external_post_url": prov_permalink, "updated_at": utc_now()}},
            )

        # NEVER overwrite previously collected valid analytics when a Story expires or temporary failure occurs!
        if outcome.preserve_cached_on_failure and _has_meaningful_cached_data(existing):
            assert existing is not None
            patch_fields: dict[str, Any] = {
                "last_attempted_at": utc_now(),
                "last_sync_error": outcome.unsupported_reason,
                "data_freshness": "expired_snapshot"
                if outcome.story_status == "expired"
                else "stale_cached",
                "updated_at": utc_now(),
            }
            if outcome.story_status:
                patch_fields["story_status"] = outcome.story_status
            updated_doc = await self.analytics.col.find_one_and_update(
                {"_id": existing["_id"]},
                {"$set": patch_fields},
                return_document=ReturnDocument.AFTER,
            )
            return dict(updated_doc or existing), outcome, outcome.unsupported_reason

        metrics_payload = analytics_outcome_to_fields(
            outcome,
            publication_id=pub_id,
            post_format=snap.get("post_format"),
            content_type=content_type,
        )
        if outcome.story_status == "expired":
            metrics_payload["data_freshness"] = "expired_no_snapshot"
        elif not outcome.supported:
            metrics_payload["data_freshness"] = (
                "permission_required"
                if outcome.permission_required
                else ("temporarily_failed" if outcome.temporary_failure else "unavailable")
            )

        doc = await self.analytics.upsert_metric(
            user_id=user_id,
            social_account_id=account["_id"],
            platform=str(job["platform"]),
            external_post_id=str(ext_id),
            post_id=job["post_id"],
            metrics=metrics_payload,
        )

        if outcome.supported:
            await self.snapshots.maybe_record_snapshot(
                user_id=user_id,
                publication_id=pub_id,
                post_id=job["post_id"],
                social_account_id=account["_id"],
                platform=str(job["platform"]),
                external_post_id=str(ext_id),
                content_type=content_type,
                post_format=snap.get("post_format"),
                story_status=outcome.story_status,
                provider_api_version=outcome.provider_api_version,
                data_source=outcome.data_source,
                metrics={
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
                },
                metric_availability=outcome.metric_availability,
            )

        return doc, outcome, outcome.unsupported_reason if not outcome.supported else None

    async def _assemble_insights_response(
        self,
        *,
        user_id: ObjectId,
        job: dict[str, Any],
        post: dict[str, Any] | None,
        acct: dict[str, Any] | None,
        analytics_doc: dict[str, Any] | None,
        live_outcome: AnalyticsOutcome | None = None,
        stale_warning: str | None = None,
    ) -> InstagramInsightsOut:
        snap = job.get("snapshot") or {}
        ext_id = job.get("external_post_id")
        pub_id = job["_id"]
        pub_ts = ensure_utc(
            job.get("published_at")
            or job.get("completed_at")
            or job.get("started_at")
            or job["created_at"]
        )
        pub_display = format_display_payload_safe(pub_ts)
        media_items = await self._build_media_items(
            user_id=user_id, snapshot=snap, analytics_doc=analytics_doc
        )
        content_type = (
            (analytics_doc or {}).get("content_type")
            or resolve_publication_content_type(
                platform=job["platform"],
                post_format=snap.get("post_format"),
                content_type=job.get("content_type") or snap.get("content_type"),
                media_objects=snap.get("media_objects") or [],
                provider_media=(analytics_doc or {}).get("provider_media"),
            )
        )
        story_status = (analytics_doc or {}).get("story_status")
        if content_type == "story" and story_status is None and pub_ts is not None:
            story_status = "expired" if (utc_now() - pub_ts) >= timedelta(hours=24) else "active"

        availability_raw = (analytics_doc or {}).get("metric_availability") or {}
        availability = {
            str(k): MetricAvailabilityOut(
                status=v.get("status", "unavailable"),
                reason=v.get("reason"),
                source_metric=v.get("source_metric"),
            )
            for k, v in availability_raw.items()
            if isinstance(v, dict)
        }

        views = (analytics_doc or {}).get("views")
        impressions = (analytics_doc or {}).get("impressions")
        reach = (analytics_doc or {}).get("reach")
        likes = (analytics_doc or {}).get("likes")
        comments = (analytics_doc or {}).get("comments")
        shares = (analytics_doc or {}).get("shares")
        saves = (analytics_doc or {}).get("saves")
        reposts = (analytics_doc or {}).get("reposts")
        replies = (analytics_doc or {}).get("replies")
        clicks = (analytics_doc or {}).get("clicks")
        pin_clicks = (analytics_doc or {}).get("pin_clicks")
        outbound_clicks = (analytics_doc or {}).get("outbound_clicks")
        est_minutes_watched = (analytics_doc or {}).get("estimated_minutes_watched")
        avg_view_duration_s = (analytics_doc or {}).get("average_view_duration_seconds")
        avg_view_pct = (analytics_doc or {}).get("average_view_percentage")
        subs_gained = (analytics_doc or {}).get("subscribers_gained")
        subs_lost = (analytics_doc or {}).get("subscribers_lost")
        reactions_bd = dict((analytics_doc or {}).get("reactions_breakdown") or {})
        total_interactions = (analytics_doc or {}).get("total_interactions")
        if total_interactions is None:
            total_interactions = (analytics_doc or {}).get("engagement")
        calc_interactions = bool((analytics_doc or {}).get("interactions_is_calculated", False))
        interactions_label = (
            "Available Interactions" if calc_interactions else "Total Interactions"
        )
        raw_eng_pairs = (
            [("replies", replies), ("shares", shares)]
            if content_type == "story"
            else [
                ("likes", likes),
                ("comments", comments),
                ("shares", shares),
                ("saves", saves),
                ("reposts", reposts),
            ]
        )
        stored_included = (analytics_doc or {}).get("interactions_included_metrics") or []
        included_metrics = (
            list(stored_included)
            if stored_included
            else [name for name, val in raw_eng_pairs if isinstance(val, int)]
        )
        excluded_metrics = [
            name for name, val in raw_eng_pairs if name not in included_metrics and not isinstance(val, int)
        ]
        if calc_interactions and included_metrics:
            excl_note = (
                f" (unavailable metrics excluded, not counted as zero: {', '.join(excluded_metrics)})"
                if excluded_metrics
                else ""
            )
            interactions_note: str | None = (
                f"Partial/available interactions calculated from: {', '.join(included_metrics)}{excl_note}."
            )
        elif calc_interactions:
            interactions_note = "Partial interactions calculated from available engagement metrics."
        else:
            interactions_note = None

        profile_visits = (analytics_doc or {}).get("profile_visits")
        follows = (analytics_doc or {}).get("follows")
        profile_activity = (analytics_doc or {}).get("profile_activity")
        profile_bd = (analytics_doc or {}).get("profile_activity_breakdown") or {}

        avg_watch_ms = (analytics_doc or {}).get("avg_watch_time_ms")
        total_watch_ms = (analytics_doc or {}).get("total_watch_time_ms")
        skip_rate = (analytics_doc or {}).get("skip_rate")
        replays = (analytics_doc or {}).get("replays")

        taps_f = (analytics_doc or {}).get("taps_forward")
        taps_b = (analytics_doc or {}).get("taps_back")
        swipe_f = (analytics_doc or {}).get("swipe_forward")
        exits = (analytics_doc or {}).get("exits")
        nav_total = (analytics_doc or {}).get("navigation_total")

        views_bd_out = _follower_breakdown_out(
            (analytics_doc or {}).get("views_breakdown"),
            availability_raw,
            key="views_follower_breakdown",
            total_metric=views,
        )
        inter_bd_out = _follower_breakdown_out(
            (analytics_doc or {}).get("interactions_breakdown"),
            availability_raw,
            key="interactions_follower_breakdown",
            total_metric=total_interactions,
        )

        top_sources_raw = (analytics_doc or {}).get("top_sources_of_views") or []
        top_sources = [
            SourceItemOut(
                label=str(s.get("label") or ""),
                value=int(s.get("value") or 0),
                pct=s.get("pct"),
            )
            for s in top_sources_raw
            if isinstance(s, dict) and s.get("label")
        ]

        interaction_rows: list[SourceItemOut] = []
        plat_val = str(job["platform"])
        if content_type == "story":
            raw_pairs: list[tuple[str, Any]] = [("Replies", replies), ("Shares", shares)]
        elif plat_val == SocialPlatform.YOUTUBE.value:
            raw_pairs = [("Likes", likes), ("Comments", comments), ("Shares", shares)]
        elif plat_val == SocialPlatform.FACEBOOK.value:
            raw_pairs = [("Reactions", likes), ("Comments", comments), ("Shares", shares)]
        elif plat_val == SocialPlatform.LINKEDIN.value:
            raw_pairs = [("Likes", likes), ("Comments", comments), ("Reposts / Shares", shares), ("Clicks", clicks)]
        elif plat_val == SocialPlatform.PINTEREST.value:
            raw_pairs = [("Saves", saves), ("Pin Clicks", pin_clicks), ("Outbound Clicks", outbound_clicks)]
        else:
            raw_pairs = [
                ("Likes", likes),
                ("Comments", comments),
                ("Shares", shares),
                ("Saves", saves),
                ("Reposts", reposts),
            ]
        denom_int = sum(v for _, v in raw_pairs if isinstance(v, int) and v > 0)
        for lbl, val in raw_pairs:
            if isinstance(val, int):
                pct = round((val / denom_int) * 100.0, 1) if denom_int > 0 else 0.0
                interaction_rows.append(SourceItemOut(label=lbl, value=val, pct=pct))

        synced_at = ensure_utc((analytics_doc or {}).get("synced_at"))
        last_updated_ist = format_datetime_display(synced_at) if synced_at else None
        last_attempted_at = ensure_utc(
            (analytics_doc or {}).get("last_attempted_at") or job.get("analytics_last_attempted_at")
        )
        last_attempted_ist = format_datetime_display(last_attempted_at) if last_attempted_at else None
        snapshot_count = await self.snapshots.count_for_publication(
            user_id=user_id, publication_id=pub_id
        )

        ttl = await self.redis_mgr.get_async_client().ttl(
            f"analytics_refresh:{user_id}:{pub_id}"
        )
        cooldown_rem = int(ttl) if ttl and int(ttl) > 0 else 0

        is_ig = str(job["platform"]) == SocialPlatform.INSTAGRAM.value
        if live_outcome is not None:
            perm_required = bool(live_outcome.permission_required)
            missing_perms = list(live_outcome.permission_required or [])
        else:
            missing_perms = list((analytics_doc or {}).get("missing_permissions") or [])
            perm_required = bool(
                (analytics_doc and analytics_doc.get("data_freshness") == "permission_required")
                or (analytics_doc and analytics_doc.get("permission_required_flag"))
                or bool(missing_perms)
            )
            if perm_required and not missing_perms:
                missing_perms = (
                    ["instagram_manage_insights"]
                    if is_ig
                    else (
                        ["read_insights", "pages_read_engagement", "pages_show_list"]
                        if str(job["platform"]) == SocialPlatform.FACEBOOK.value
                        else (
                            ["https://www.googleapis.com/auth/yt-analytics.readonly"]
                            if str(job["platform"]) == SocialPlatform.YOUTUBE.value
                            else []
                        )
                    )
                )

        acct_disc, disc_msg, pub_stat, sync_stat = _derive_statuses(
            job=job, acct=acct, analytics_doc=analytics_doc, live_outcome=live_outcome
        )
        ins_prov_status = str(
            job.get("provider_status")
            or (
                PublicationStatus.STATUS_UNAVAILABLE.value
                if str(job.get("publication_status") or "") == PublicationStatus.PERMISSION_REQUIRED.value
                else pub_stat
            )
        )
        ins_perm_status = (
            "account_disconnected"
            if acct_disc
            else (
                "permission_required"
                if perm_required or sync_stat == AnalyticsSyncStatus.PERMISSION_REQUIRED.value
                else (
                    "unsupported"
                    if sync_stat == AnalyticsSyncStatus.UNSUPPORTED.value
                    else (
                        "granted"
                        if sync_stat in (AnalyticsSyncStatus.SYNCED.value, AnalyticsSyncStatus.PROCESSING.value)
                        else (job.get("analytics_permission_status") or "unknown")
                    )
                )
            )
        )
        ins_del_dt = ensure_utc(
            job.get("deleted_at")
            or job.get("deleted_from_provider_at")
            or job.get("deleted_locally_at")
        )
        ins_del_source = job.get("deletion_source") or (
            "external"
            if pub_stat == PublicationStatus.DELETED_EXTERNALLY.value
            else (
                "user"
                if pub_stat == PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value
                or job.get("hidden_from_history")
                else None
            )
        )
        ins_vis = job.get("provider_visibility_status") or snap.get("visibility")
        plat_enum = SocialPlatform(job["platform"])
        caps = PLATFORM_CAPABILITIES.get(plat_enum)
        is_shorts = bool(
            (analytics_doc or {}).get("provider_media", {}).get("is_shorts")
            or content_type == "shorts"
            or (snap.get("post_format") == "shorts")
        )
        yt_metrics = (
            {
                "is_shorts": is_shorts,
                "views": views,
                "likes": likes,
                "comments": comments,
                "shares": shares,
                "engaged_views": (analytics_doc or {}).get("engaged_views"),
                "estimated_minutes_watched": est_minutes_watched,
                "average_view_duration_seconds": avg_view_duration_s,
                "average_view_percentage": avg_view_pct,
                "subscribers_gained": subs_gained,
                "subscribers_lost": subs_lost,
                "net_subscribers": (
                    int(subs_gained) - int(subs_lost or 0)
                    if isinstance(subs_gained, int)
                    else None
                ),
            }
            if plat_enum == SocialPlatform.YOUTUBE
            else None
        )
        platform_metrics_payload = {
            "impressions": impressions,
            "clicks": clicks,
            "pin_clicks": pin_clicks,
            "outbound_clicks": outbound_clicks,
            "engaged_views": (analytics_doc or {}).get("engaged_views"),
            "estimated_minutes_watched": est_minutes_watched,
            "average_view_duration_seconds": avg_view_duration_s,
            "average_view_percentage": avg_view_pct,
            "subscribers_gained": subs_gained,
            "subscribers_lost": subs_lost,
            "replays": replays,
            "video_3s_views": (analytics_doc or {}).get("video_3s_views"),
            "reactions_breakdown": reactions_bd,
        }

        demographics_raw = (analytics_doc or {}).get("audience_demographics") or {}
        demo_status = demographics_raw.get("status")
        if not demo_status:
            if demographics_raw.get("eligible"):
                demo_status = "available"
            elif perm_required:
                demo_status = "permission_required"
            else:
                demo_status = "unavailable"
        demographics = AudienceDemographicsOut(
            account_level=True,
            disclaimer=demographics_raw.get(
                "disclaimer",
                "Account audience demographics — not specific to this publication.",
            ),
            eligible=bool(demographics_raw.get("eligible", False)),
            status=demo_status,
            metric_source=demographics_raw.get("metric_source"),
            timeframe=demographics_raw.get("timeframe"),
            reason=demographics_raw.get("reason")
            or (
                "Instagram insights permission (instagram_manage_insights) is required to access audience demographics."
                if (perm_required and is_ig)
                else (
                    "Audience demographic breakdown requires >=100 followers/engagements and instagram_manage_insights."
                    if is_ig
                    else f"Audience demographic breakdown is not exposed via {str(job['platform']).title()} post analytics API."
                )
            ),
            gender=[DemographicEntryOut(**d) for d in (demographics_raw.get("gender") or [])],
            age=[DemographicEntryOut(**d) for d in (demographics_raw.get("age") or [])],
            country=[DemographicEntryOut(**d) for d in (demographics_raw.get("country") or [])],
            city=[DemographicEntryOut(**d) for d in (demographics_raw.get("city") or [])],
        )

        prov_media = (analytics_doc or {}).get("provider_media") or {}
        permalink = job.get("external_post_url") or prov_media.get("permalink")
        api_ver = (
            (live_outcome.provider_api_version if live_outcome else None)
            or (analytics_doc or {}).get("provider_api_version")
            or (
                (self.settings.META_GRAPH_VERSION or "v22.0")
                if str(job["platform"]) in ("instagram", "facebook")
                else "v1"
            )
        )

        pa_avail = availability.get("profile_activity") or availability.get("profile_visits") or availability.get("follows")
        pa_reason: str | None = None
        if profile_visits is None and follows is None and profile_activity is None:
            if pa_avail and pa_avail.reason:
                pa_reason = pa_avail.reason
            else:
                pa_reason = f"Media-attributed profile activity metrics were not returned for this {content_type}."

        wa_campaign_summary: dict[str, int] | None = None
        if plat_enum == SocialPlatform.WHATSAPP:
            sibling_jobs = await self.jobs.col.find(
                {"user_id": user_id, "post_id": job["post_id"], "platform": SocialPlatform.WHATSAPP.value}
            ).to_list(length=500)
            if sibling_jobs:
                summary = {"total": len(sibling_jobs), "accepted": 0, "sent": 0, "delivered": 0, "read": 0, "failed": 0}
                for sj in sibling_jobs:
                    if sj.get("status") == PublishJobStatus.FAILED.value:
                        summary["failed"] += 1
                        continue
                    wst = str(sj.get("whatsapp_message_status") or sj.get("webhook_delivery_status") or "accepted").lower()
                    if wst == "failed":
                        summary["failed"] += 1
                    elif wst == "read":
                        summary["read"] += 1
                        summary["delivered"] += 1
                        summary["sent"] += 1
                    elif wst == "delivered":
                        summary["delivered"] += 1
                        summary["sent"] += 1
                    elif wst == "sent":
                        summary["sent"] += 1
                    else:
                        summary["accepted"] += 1
                wa_campaign_summary = summary

        return InstagramInsightsOut(
            publication_id=str(pub_id),
            post_id=str(job["post_id"]),
            platform=SocialPlatform(job["platform"]),
            connected_account={
                "id": str(job["social_account_id"]),
                "platform_account_id": (acct or {}).get("platform_account_id")
                or snap.get("platform_account_id"),
                "username": (acct or {}).get("username") or snap.get("username"),
                "display_name": (acct or {}).get("display_name") or snap.get("display_name"),
                "profile_image_url": (acct or {}).get("profile_image_url"),
                "account_type": (acct or {}).get("account_type") or snap.get("account_type"),
                "status": (acct or {}).get("status"),
                "scopes": (acct or {}).get("scopes") or [],
            },
            external_post_id=ext_id,
            creation_id=job.get("creation_id"),
            content_type=content_type,
            post_format=snap.get("post_format"),
            published_at=pub_ts,
            published_date_ist=pub_display["date"] if pub_display else None,
            published_time_ist=pub_display["time"] if pub_display else None,
            caption=str(snap.get("caption") or (post or {}).get("description") or ""),
            media_items=media_items,
            provider_media=prov_media,
            permalink=permalink,
            publishing_status=str(job.get("status") or ""),
            publication_status=pub_stat,
            provider_status=ins_prov_status,
            publication_status_reason=job.get("publication_status_reason"),
            publication_status_checked_at=job.get("publication_status_checked_at"),
            analytics_sync_status=sync_stat,
            analytics_permission_status=ins_perm_status,
            visibility=str(ins_vis) if ins_vis else None,
            deleted_at=ins_del_dt,
            deleted_at_ist=format_datetime_display(ins_del_dt) if ins_del_dt else None,
            deletion_source=ins_del_source,
            account_disconnected=acct_disc,
            disconnected_message=disc_msg,
            deletion_supported=bool(caps and caps.supports_delete),
            is_shorts=is_shorts,
            story_status=story_status,
            overview=InsightsOverviewOut(
                views=views,
                impressions=impressions,
                accounts_reached=reach,
                total_interactions=total_interactions,
                interactions_label=interactions_label,
                interactions_is_calculated=calc_interactions,
                interactions_included_metrics=included_metrics,
                interactions_formula_note=interactions_note,
                profile_activity=profile_activity,
                replies=replies,
                clicks=clicks,
                total_watch_time_ms=total_watch_ms,
                avg_watch_time_ms=avg_watch_ms,
                navigation_actions=nav_total,
            ),
            engagement=InsightsEngagementOut(
                likes=likes,
                comments=comments,
                shares=shares,
                saves=saves,
                reposts=reposts,
                replies=replies,
            ),
            views_breakdown=ViewsBreakdownOut(
                total_views=views,
                accounts_reached=reach,
                follower_breakdown=views_bd_out,
                top_sources=top_sources,
                top_sources_supported=len(top_sources) > 0,
                top_sources_reason=(
                    None
                    if top_sources
                    else (
                        "Traffic sources are still processing or unavailable for this video."
                        if plat_enum == SocialPlatform.YOUTUBE
                        else f"Top sources breakdown is not exposed for this {content_type} by {plat_enum.value.title()} API {api_ver}."
                    )
                ),
            ),
            interactions_breakdown=InteractionsBreakdownOut(
                total_interactions=total_interactions,
                interactions_label=interactions_label,
                is_calculated=calc_interactions,
                included_metrics=included_metrics,
                formula_note=interactions_note,
                follower_breakdown=inter_bd_out,
                items=interaction_rows,
            ),
            profile_activity=ProfileActivityOut(
                attribution="media_attributed",
                total=profile_activity,
                profile_visits=profile_visits,
                follows=follows,
                action_breakdown=profile_bd,
                supported=is_ig and (
                    profile_visits is not None
                    or follows is not None
                    or profile_activity is not None
                ),
                reason=pa_reason,
            ),
            reel_performance=ReelPerformanceOut(
                applicable=(
                    (is_ig and content_type == "reel")
                    or (plat_enum == SocialPlatform.FACEBOOK and content_type in ("video", "reel"))
                ),
                total_watch_time_ms=total_watch_ms,
                total_watch_time_formatted=format_duration_ms(total_watch_ms),
                avg_watch_time_ms=avg_watch_ms,
                avg_watch_time_formatted=format_duration_ms(avg_watch_ms),
                skip_rate=skip_rate,
                replays=replays,
                retention_curve_note=(
                    f"Video watch metrics reported by Facebook Graph API {api_ver}."
                    if plat_enum == SocialPlatform.FACEBOOK
                    else f"Video retention curve data is not exposed by Instagram Graph API {api_ver}."
                ),
            ),
            story_navigation=StoryNavigationOut(
                applicable=is_ig and content_type == "story",
                story_status=story_status,
                total_navigation=nav_total,
                taps_forward=taps_f,
                taps_back=taps_b,
                swipe_forward=swipe_f,
                exits=exits,
                viewer_list_note=f"Instagram Graph API {api_ver} does not expose individual Story viewer identities.",
            ),
            audience_demographics=demographics,
            youtube_metrics=yt_metrics,
            platform_metrics=platform_metrics_payload,
            reactions_breakdown=reactions_bd,
            processing_delay_note=(analytics_doc or {}).get("processing_delay_note"),
            metric_availability=availability,
            last_updated_at=synced_at,
            last_updated_ist=last_updated_ist,
            last_attempted_at=last_attempted_at,
            last_attempted_ist=last_attempted_ist,
            data_freshness=(analytics_doc or {}).get("data_freshness") or "never_synced",
            snapshot_count=snapshot_count,
            stale_warning=disc_msg or stale_warning or (analytics_doc or {}).get("last_sync_error"),
            safe_error=(analytics_doc or {}).get("unsupported_reason")
            if analytics_doc and not analytics_doc.get("supported") and not disc_msg
            else None,
            permission_required=perm_required,
            missing_permissions=missing_perms,
            refresh_cooldown_remaining_seconds=cooldown_rem,
            provider_api_version=api_ver,
            provider_ids=dict(job.get("provider_ids") or {}),
            whatsapp_details=_build_whatsapp_details(
                job=job, acct=acct, snap=snap, campaign_summary=wa_campaign_summary
            ),
            telegram_details=_build_telegram_details(job=job, acct=acct, snap=snap),
            linkedin_details=_build_linkedin_details(
                job=job,
                acct=acct,
                snap=snap,
                analytics_doc=analytics_doc,
                settings=self.settings,
            ),
        )

    async def get_publication_insights(
        self,
        user_id: ObjectId,
        publication_id: str,
        *,
        auto_sync_if_empty: bool = True,
    ) -> InstagramInsightsOut:
        job, post, acct = await self._resolve_publication(user_id, publication_id)
        ext_id = job.get("external_post_id")
        if job.get("status") != PublishJobStatus.PUBLISHED.value or not ext_id:
            raise ValidationException(
                message="Insights are only available for successfully published publications.",
                code=ErrorCode.VALIDATION_ERROR,
            )

        analytics_doc = await self.analytics.col.find_one(
            {
                "user_id": user_id,
                "social_account_id": job["social_account_id"],
                "external_post_id": str(ext_id),
            }
        )
        outcome: AnalyticsOutcome | None = None
        stale_warning: str | None = None
        should_recheck = analytics_doc is None or (
            analytics_doc.get("data_freshness")
            in ("permission_required", "unavailable", "temporarily_failed")
        )
        if should_recheck and auto_sync_if_empty:
            analytics_doc, outcome, stale_warning = await self.sync_single_publication(
                user_id=user_id,
                job=job,
                account=acct,
                enforce_cooldown=False,
            )

        return await self._assemble_insights_response(
            user_id=user_id,
            job=job,
            post=post,
            acct=acct,
            analytics_doc=analytics_doc,
            live_outcome=outcome,
            stale_warning=stale_warning,
        )

    async def refresh_publication_insights(
        self, user_id: ObjectId, publication_id: str
    ) -> InstagramInsightsOut:
        job, post, acct = await self._resolve_publication(user_id, publication_id)
        analytics_doc, outcome, stale_warning = await self.sync_single_publication(
            user_id=user_id,
            job=job,
            account=acct,
            enforce_cooldown=True,
        )
        return await self._assemble_insights_response(
            user_id=user_id,
            job=job,
            post=post,
            acct=acct,
            analytics_doc=analytics_doc,
            live_outcome=outcome,
            stale_warning=stale_warning,
        )

    async def get_publication_trends(
        self,
        user_id: ObjectId,
        publication_id: str,
        *,
        range_key: str = "since_publication",
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> InsightsTrendsOut:
        job, _, acct = await self._resolve_publication(user_id, publication_id)
        snap = job.get("snapshot") or {}
        pub_id = job["_id"]
        now = utc_now()
        since_dt: datetime | None = None
        until_dt: datetime | None = None

        if range_key == "7d":
            since_dt = now - timedelta(days=7)
        elif range_key == "30d":
            since_dt = now - timedelta(days=30)
        elif range_key == "custom":
            since_dt = ensure_utc(start_date)
            until_dt = ensure_utc(end_date)

        rows = await self.snapshots.list_trends(
            user_id=user_id,
            publication_id=pub_id,
            since_dt=since_dt,
            until_dt=until_dt,
        )

        existing_a = (
            await self.analytics.col.find_one(
                {
                    "user_id": user_id,
                    "social_account_id": job["social_account_id"],
                    "external_post_id": str(job["external_post_id"]),
                }
            )
            if job.get("external_post_id")
            else None
        )
        provider_daily = list((existing_a or {}).get("daily_metrics") or [])

        points: list[TrendPointOut] = []
        metric_type = "cumulative_lifetime_snapshots"
        if provider_daily:
            metric_type = "provider_daily_reports"
            for item in provider_daily:
                day_raw = str(item.get("day") or "")[:10]
                if not day_raw:
                    continue
                try:
                    dt = datetime.fromisoformat(f"{day_raw}T00:00:00+00:00")
                except ValueError:
                    continue
                if since_dt and dt < since_dt:
                    continue
                if until_dt and dt > until_dt:
                    continue
                d_likes = item.get("likes")
                d_comments = item.get("comments")
                d_shares = item.get("shares")
                d_saves = item.get("saves")
                eng_vals = [
                    v
                    for v in (d_likes, d_comments, d_shares, d_saves, item.get("pin_clicks"), item.get("outbound_clicks"))
                    if isinstance(v, (int, float))
                ]
                d_inter = int(sum(eng_vals)) if eng_vals else None
                est_min = item.get("estimatedMinutesWatched")
                avg_sec = item.get("averageViewDuration")
                points.append(
                    TrendPointOut(
                        collected_at=dt,
                        label_ist=format_date_display(dt),
                        date_ist=format_date_display(dt),
                        time_ist=format_time_display(dt),
                        views=int(item["views"]) if item.get("views") is not None else None,
                        reach=None,
                        likes=int(d_likes) if d_likes is not None else None,
                        comments=int(d_comments) if d_comments is not None else None,
                        shares=int(d_shares) if d_shares is not None else None,
                        saves=int(d_saves) if d_saves is not None else None,
                        total_interactions=d_inter,
                        avg_watch_time_ms=round(float(avg_sec) * 1000) if avg_sec is not None else None,
                        total_watch_time_ms=round(float(est_min) * 60_000) if est_min is not None else None,
                    )
                )

        if not points:
            metric_type = "cumulative_lifetime_snapshots"
            # Backfill one point strictly if Analytics exists yet Snapshot hasn't been created
            if not rows and existing_a and existing_a.get("supported"):
                snap_doc, _ = await self.snapshots.maybe_record_snapshot(
                    user_id=user_id,
                    publication_id=pub_id,
                    post_id=job["post_id"],
                    social_account_id=job["social_account_id"],
                    platform=str(job["platform"]),
                    external_post_id=str(job["external_post_id"]),
                    content_type=existing_a.get("content_type")
                    or resolve_publication_content_type(
                        platform=job["platform"],
                        post_format=snap.get("post_format"),
                        content_type=job.get("content_type") or snap.get("content_type"),
                        media_objects=snap.get("media_objects") or [],
                    ),
                    post_format=snap.get("post_format"),
                    story_status=existing_a.get("story_status"),
                    metrics={
                        k: existing_a.get(k)
                        for k in (
                            "views",
                            "reach",
                            "likes",
                            "comments",
                            "shares",
                            "saves",
                            "reposts",
                            "total_interactions",
                            "profile_visits",
                            "follows",
                            "replies",
                            "avg_watch_time_ms",
                            "total_watch_time_ms",
                        )
                    },
                    metric_availability=existing_a.get("metric_availability") or {},
                )
                rows = [snap_doc]

            for row in rows:
                ts = ensure_utc(row.get("collected_at")) or now
                m = row.get("metrics") or {}
                points.append(
                    TrendPointOut(
                        collected_at=ts,
                        label_ist=format_datetime_display(ts),
                        date_ist=format_date_display(ts),
                        time_ist=format_time_display(ts),
                        views=m.get("views"),
                        reach=m.get("reach"),
                        likes=m.get("likes"),
                        comments=m.get("comments"),
                        shares=m.get("shares"),
                        saves=m.get("saves"),
                        reposts=m.get("reposts"),
                        total_interactions=m.get("total_interactions"),
                        profile_visits=m.get("profile_visits"),
                        follows=m.get("follows"),
                        replies=m.get("replies"),
                        avg_watch_time_ms=m.get("avg_watch_time_ms"),
                        total_watch_time_ms=m.get("total_watch_time_ms"),
                    )
                )

        content_type = resolve_publication_content_type(
            platform=job["platform"],
            post_format=snap.get("post_format"),
            content_type=job.get("content_type") or snap.get("content_type"),
            media_objects=snap.get("media_objects") or [],
        )
        has_enough = len(points) >= 2
        if metric_type == "provider_daily_reports":
            note = (
                f"Historical daily breakdown fetched directly from {str(job['platform']).title()} Analytics API."
                if has_enough
                else "Daily analytics report returned only one day so far."
            )
        else:
            note = (
                "Trend line reflects cumulative lifetime metrics recorded across periodic SocialSphere snapshots."
                if has_enough
                else (
                    "Only one analytics snapshot has been collected so far. Trends will populate automatically as new snapshots are collected."
                    if len(points) == 1
                    else "No analytics snapshots collected yet for this date range."
                )
            )
        return InsightsTrendsOut(
            publication_id=str(pub_id),
            content_type=content_type,
            range=range_key,
            metric_type=metric_type,
            has_enough_points=has_enough,
            note=note,
            points=points,
        )

    async def list_publication_comments(
        self,
        user_id: ObjectId,
        publication_id: str,
        *,
        limit: int = 25,
        after: str | None = None,
    ) -> InstagramCommentsListOut:
        job, _, acct = await self._resolve_publication(user_id, publication_id)
        ext_id = job.get("external_post_id")
        snap = job.get("snapshot") or {}
        if job.get("platform") != SocialPlatform.INSTAGRAM.value:
            raise UnsupportedFeatureException(
                message="Comments endpoint currently supports Instagram publications only."
            )
        if snap.get("post_format") == "story":
            return InstagramCommentsListOut(
                publication_id=str(job["_id"]),
                external_post_id=ext_id,
                supported=False,
                can_moderate=False,
                reason="Instagram Stories use private Replies rather than public comments.",
                items=[],
            )
        if job.get("status") != PublishJobStatus.PUBLISHED.value or not ext_id or acct is None:
            return InstagramCommentsListOut(
                publication_id=str(job["_id"]),
                external_post_id=ext_id,
                supported=False,
                can_moderate=False,
                reason="Publication must be live and connected to retrieve Instagram comments.",
                items=[],
            )

        scopes = {str(s) for s in (acct.get("scopes") or []) if s}
        can_mod = not scopes or bool(
            scopes.intersection(
                {"instagram_manage_comments", "instagram_business_manage_comments"}
            )
        )

        access_token = await self.token_service.get_valid_access_token_async(
            self.db, user_id=user_id, account=acct
        )
        ig_adapter = InstagramAdapter(self.settings)
        res = await ig_adapter.fetch_media_comments(
            access_token=access_token,
            external_post_id=str(ext_id),
            limit=limit,
            after=after,
        )
        items: list[InstagramCommentOut] = []
        for entry in res.get("items", []):
            replies = [
                InstagramCommentReplyOut(
                    id=rep["id"],
                    username=rep.get("username"),
                    text=rep["text"],
                    timestamp=rep.get("timestamp"),
                    timestamp_ist=_format_provider_ts(rep.get("timestamp")),
                    hidden=bool(rep.get("hidden", False)),
                )
                for rep in (entry.get("replies") or [])
            ]
            items.append(
                InstagramCommentOut(
                    id=entry["id"],
                    username=entry.get("username"),
                    text=entry["text"],
                    timestamp=entry.get("timestamp"),
                    timestamp_ist=_format_provider_ts(entry.get("timestamp")),
                    hidden=bool(entry.get("hidden", False)),
                    replies=replies,
                )
            )
        existing_a = await self.analytics.col.find_one(
            {
                "user_id": user_id,
                "social_account_id": acct["_id"],
                "external_post_id": str(ext_id),
            }
        )
        return InstagramCommentsListOut(
            publication_id=str(job["_id"]),
            external_post_id=str(ext_id),
            supported=bool(res.get("supported", False)),
            can_moderate=can_mod and bool(res.get("supported", False)),
            permission_required=bool(res.get("permission_required", False)),
            reason=res.get("reason"),
            total_count=(existing_a or {}).get("comments"),
            next_cursor=res.get("next_cursor"),
            has_more=bool(res.get("has_more", False)),
            items=items,
        )

    async def reply_to_comment(
        self,
        user_id: ObjectId,
        publication_id: str,
        comment_id: str,
        message: str,
    ) -> dict[str, Any]:
        job, _, acct = await self._resolve_publication(user_id, publication_id)
        if acct is None or job.get("platform") != SocialPlatform.INSTAGRAM.value:
            raise UnsupportedFeatureException(
                message="Comment replies are only supported on connected Instagram publications."
            )
        access_token = await self.token_service.get_valid_access_token_async(
            self.db, user_id=user_id, account=acct
        )
        return await InstagramAdapter(self.settings).reply_to_comment(
            access_token=access_token, comment_id=comment_id, message=message
        )

    async def moderate_comment(
        self,
        user_id: ObjectId,
        publication_id: str,
        comment_id: str,
        *,
        action: str,
        confirm: bool = False,
    ) -> dict[str, Any]:
        if action == "delete" and not confirm:
            raise ValidationException(
                message="Explicit confirmation (confirm=true) is required before deleting a comment."
            )
        job, _, acct = await self._resolve_publication(user_id, publication_id)
        if acct is None or job.get("platform") != SocialPlatform.INSTAGRAM.value:
            raise UnsupportedFeatureException(
                message="Comment moderation is only supported on connected Instagram publications."
            )
        access_token = await self.token_service.get_valid_access_token_async(
            self.db, user_id=user_id, account=acct
        )
        return await InstagramAdapter(self.settings).moderate_comment(
            access_token=access_token, comment_id=comment_id, action=action
        )

    async def sync_publication_status(
        self, user_id: ObjectId, publication_id: str
    ) -> SyncPublicationStatusOut:
        """Verify live provider existence of a published destination post without overwriting cached analytics."""
        job, _, acct = await self._resolve_publication(user_id, publication_id)
        ext_id = job.get("external_post_id")
        now = utc_now()
        plat_enum = SocialPlatform(job["platform"])
        if job.get("status") != PublishJobStatus.PUBLISHED.value or not ext_id:
            raise ValidationException(
                message="Only published records can be synchronized with the social provider.",
                code=ErrorCode.VALIDATION_ERROR,
            )

        if job.get("publication_status") == PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value:
            return SyncPublicationStatusOut(
                publication_id=str(job["_id"]),
                platform=plat_enum,
                publication_status=PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value,
                reason="Publication was deleted through SocialSphere.",
                checked_at=now,
                checked_at_ist=format_datetime_display(now),
                external_post_url=job.get("external_post_url"),
            )

        if acct is None or acct.get("status") != ConnectionStatus.CONNECTED.value:
            await self.jobs.col.update_one(
                {"_id": job["_id"]},
                {
                    "$set": {
                        "publication_status": PublicationStatus.ACCOUNT_DISCONNECTED.value,
                        "publication_status_checked_at": now,
                        "publication_status_reason": DISCONNECTED_NOTICE,
                        "updated_at": now,
                    }
                },
            )
            return SyncPublicationStatusOut(
                publication_id=str(job["_id"]),
                platform=plat_enum,
                publication_status=PublicationStatus.ACCOUNT_DISCONNECTED.value,
                reason=DISCONNECTED_NOTICE,
                checked_at=now,
                checked_at_ist=format_datetime_display(now),
                external_post_url=job.get("external_post_url"),
            )

        try:
            access_token = await self.token_service.get_valid_access_token_async(
                self.db, user_id=user_id, account=acct
            )
        except Exception as exc:
            reason = f"Token could not be verified ({exc}). Reconnect account to check status."
            await self.jobs.col.update_one(
                {"_id": job["_id"]},
                {
                    "$set": {
                        "publication_status": PublicationStatus.ACCOUNT_DISCONNECTED.value,
                        "publication_status_checked_at": now,
                        "publication_status_reason": reason,
                        "updated_at": now,
                    }
                },
            )
            return SyncPublicationStatusOut(
                publication_id=str(job["_id"]),
                platform=plat_enum,
                publication_status=PublicationStatus.ACCOUNT_DISCONNECTED.value,
                reason=reason,
                checked_at=now,
                checked_at_ist=format_datetime_display(now),
                external_post_url=job.get("external_post_url"),
            )

        adapter = get_social_adapter(plat_enum, settings=self.settings)
        snap = job.get("snapshot") or {}
        st_sig = inspect.signature(adapter.fetch_post_status_sync)
        st_kwargs: dict[str, Any] = {
            "access_token": access_token,
            "account": acct,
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
        res = await asyncio.to_thread(adapter.fetch_post_status_sync, **st_kwargs)
        state = str(res.get("state") or "")
        exists = res.get("exists")
        existing_pub = str(job.get("publication_status") or PublicationStatus.PUBLISHED.value)
        if existing_pub == PublicationStatus.PERMISSION_REQUIRED.value:
            existing_pub = PublicationStatus.PUBLISHED.value

        if exists is True or state == "published":
            new_pub_status = PublicationStatus.PUBLISHED.value
            new_prov_status = PublicationStatus.PUBLISHED.value
        elif exists is False or state == "deleted_externally":
            new_pub_status = PublicationStatus.DELETED_EXTERNALLY.value
            new_prov_status = PublicationStatus.DELETED_EXTERNALLY.value
        elif state == "account_disconnected":
            new_pub_status = PublicationStatus.ACCOUNT_DISCONNECTED.value
            new_prov_status = PublicationStatus.ACCOUNT_DISCONNECTED.value
        elif state in ("status_unavailable", "permission_required", "unsupported"):
            # Read-permission restrictions or unsupported status APIs must NEVER mark a published post as PERMISSION REQUIRED or DELETED.
            new_pub_status = (
                existing_pub
                if existing_pub
                in (
                    PublicationStatus.DELETED_EXTERNALLY.value,
                    PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value,
                )
                else PublicationStatus.PUBLISHED.value
            )
            new_prov_status = PublicationStatus.STATUS_UNAVAILABLE.value
        elif state == "publication_inaccessible":
            new_pub_status = PublicationStatus.PUBLICATION_INACCESSIBLE.value
            new_prov_status = PublicationStatus.PUBLICATION_INACCESSIBLE.value
        else:
            new_pub_status = PublicationStatus.SYNCHRONIZATION_FAILED.value
            new_prov_status = PublicationStatus.SYNCHRONIZATION_FAILED.value

        patch: dict[str, Any] = {
            "publication_status": new_pub_status,
            "provider_status": new_prov_status,
            "publication_status_checked_at": now,
            "publication_status_reason": res.get("reason"),
            "updated_at": now,
        }
        del_dt = ensure_utc(job.get("deleted_at") or job.get("deleted_from_provider_at"))
        del_source = job.get("deletion_source")
        if new_pub_status == PublicationStatus.DELETED_EXTERNALLY.value:
            del_dt = del_dt or now
            del_source = "external"
            patch["deleted_from_provider_at"] = del_dt
            patch["deleted_at"] = del_dt
            patch["deletion_source"] = "external"
        new_link = res.get("permalink_url") or res.get("permalink")
        if new_link and not job.get("external_post_url"):
            patch["external_post_url"] = new_link
        await self.jobs.col.update_one({"_id": job["_id"]}, {"$set": patch})

        return SyncPublicationStatusOut(
            publication_id=str(job["_id"]),
            platform=plat_enum,
            publication_status=new_pub_status,
            provider_status=new_prov_status,
            reason=res.get("reason"),
            checked_at=now,
            checked_at_ist=format_datetime_display(now),
            deleted_at=del_dt,
            deleted_at_ist=format_datetime_display(del_dt) if del_dt else None,
            deletion_source=del_source,
            external_post_url=patch.get("external_post_url") or job.get("external_post_url"),
        )

    async def delete_publication(
        self,
        user_id: ObjectId,
        publication_id: str,
        *,
        mode: str,
        confirm: bool = False,
    ) -> DeletePublicationOut:
        """Delete a single destination publication via official provider API and/or hide it from local History."""
        if not confirm:
            raise ValidationException(
                message="Explicit confirmation (confirm=true) is required to delete a publication.",
                code=ErrorCode.CONFIRMATION_REQUIRED,
            )

        job, _, acct = await self._resolve_publication(user_id, publication_id)
        plat_enum = SocialPlatform(job["platform"])
        ext_id = job.get("external_post_id")
        ext_url = job.get("external_post_url")
        caps = PLATFORM_CAPABILITIES.get(plat_enum)
        supports_delete = bool(caps and caps.supports_delete)
        now = utc_now()

        if mode == "remove_from_history":
            await self.jobs.col.update_one(
                {"_id": job["_id"], "user_id": user_id},
                {
                    "$set": {
                        "hidden_from_history": True,
                        "deleted_locally_at": now,
                        "deleted_at": job.get("deleted_at") or now,
                        "deletion_source": job.get("deletion_source") or "user",
                        "deletion_mode": "history_only",
                        "updated_at": now,
                    }
                },
            )
            return DeletePublicationOut(
                publication_id=str(job["_id"]),
                platform=plat_enum,
                mode=mode,
                supports_api_delete=supports_delete,
                deleted_from_provider=False,
                removed_from_history=True,
                publication_status=str(job.get("publication_status") or PublicationStatus.PUBLISHED.value),
                external_post_url=ext_url,
                message="Publication removed from SocialSphere History. The post on the social platform was left untouched.",
            )

        if not ext_id or job.get("status") != PublishJobStatus.PUBLISHED.value:
            raise ValidationException(
                message="Only published destination posts with a provider publication ID can be deleted from social media.",
                code=ErrorCode.VALIDATION_ERROR,
            )

        if not supports_delete:
            return DeletePublicationOut(
                publication_id=str(job["_id"]),
                platform=plat_enum,
                mode=mode,
                supports_api_delete=False,
                deleted_from_provider=False,
                removed_from_history=False,
                publication_status=str(job.get("publication_status") or PublicationStatus.PUBLISHED.value),
                external_post_url=ext_url,
                message=(
                    f"{caps.display_name if caps else plat_enum.value.title()} does not support API deletion of published posts. "
                    "Use 'Open Original Post' to delete it manually on the platform, or choose 'Remove from SocialSphere History only'."
                ),
            )

        if acct is None or acct.get("status") != ConnectionStatus.CONNECTED.value:
            raise ValidationException(
                message=DISCONNECTED_NOTICE,
                code=ErrorCode.VALIDATION_ERROR,
            )

        try:
            access_token = await self.token_service.get_valid_access_token_async(
                self.db, user_id=user_id, account=acct
            )
        except Exception as exc:
            raise ValidationException(
                message=f"Could not verify {plat_enum.value.title()} access token ({exc}). Reconnect account before deleting.",
                code=ErrorCode.VALIDATION_ERROR,
            ) from exc

        snap = job.get("snapshot") or {}
        adapter = get_social_adapter(plat_enum, settings=self.settings)
        del_sig = inspect.signature(adapter.delete_post_sync)
        del_kwargs: dict[str, Any] = {
            "access_token": access_token,
            "account": acct,
            "external_post_id": str(ext_id),
            "post_format": snap.get("post_format"),
        }
        if "provider_ids" in del_sig.parameters:
            del_kwargs["provider_ids"] = job.get("provider_ids") or {}
        res = await asyncio.to_thread(adapter.delete_post_sync, **del_kwargs)

        if not res.get("supported", True):
            return DeletePublicationOut(
                publication_id=str(job["_id"]),
                platform=plat_enum,
                mode=mode,
                supports_api_delete=False,
                deleted_from_provider=False,
                removed_from_history=False,
                publication_status=str(job.get("publication_status") or PublicationStatus.PUBLISHED.value),
                external_post_url=ext_url,
                message=str(res.get("message") or "Provider does not support API deletion."),
            )

        already_gone = bool(res.get("already_deleted"))
        if not res.get("success") and not already_gone:
            raise ValidationException(
                message=str(res.get("message") or "Failed to delete publication from social media."),
                code=str(res.get("error_code") or ErrorCode.PROVIDER_ERROR),
            )

        new_pub_status = (
            PublicationStatus.DELETED_EXTERNALLY.value
            if already_gone
            else PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value
        )
        remove_local = mode == "delete_both"
        update_doc: dict[str, Any] = {
            "publication_status": new_pub_status,
            "provider_status": new_pub_status,
            "publication_status_checked_at": now,
            "publication_status_reason": (
                "Confirmed already absent on provider during deletion."
                if already_gone
                else "Deleted on social media through SocialSphere."
            ),
            "deleted_from_provider_at": now,
            "deleted_at": now,
            "deletion_source": "external" if already_gone else "user",
            "deletion_mode": mode,
            "updated_at": now,
        }
        if remove_local:
            update_doc["hidden_from_history"] = True
            update_doc["deleted_locally_at"] = now

        await self.jobs.col.update_one(
            {"_id": job["_id"], "user_id": user_id},
            {"$set": update_doc},
        )
        return DeletePublicationOut(
            publication_id=str(job["_id"]),
            platform=plat_enum,
            mode=mode,
            supports_api_delete=True,
            deleted_from_provider=True,
            removed_from_history=remove_local,
            publication_status=new_pub_status,
            external_post_url=ext_url,
            message=(
                "Publication was already absent on the social platform; SocialSphere status has been updated."
                if already_gone
                else f"Successfully deleted publication from {caps.display_name if caps else plat_enum.value.title()}."
            ),
        )


def format_display_payload_safe(dt: datetime | None) -> dict[str, str] | None:
    if dt is None:
        return None
    return {
        "date": format_date_display(dt),
        "time": format_time_display(dt),
        "datetime": format_datetime_display(dt),
    }


def _format_provider_ts(raw_ts: str | None) -> str | None:
    if not raw_ts:
        return None
    try:
        normalized = str(raw_ts).replace("Z", "+00:00")
        if normalized.endswith("+0000"):
            normalized = normalized[:-5] + "+00:00"
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return format_datetime_display(dt)
    except Exception:
        return raw_ts
