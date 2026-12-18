import ipaddress
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from app.core.config import Settings, get_settings
from app.core.constants import PLATFORM_CAPABILITIES, ErrorCode, PlatformCapabilities
from app.core.exceptions import ExternalProviderException, UnsupportedFeatureException
from app.enums.media import MediaType
from app.enums.social import AccountType, SocialPlatform


@dataclass
class OAuthTokenBundle:
    access_token: str
    refresh_token: str | None = None
    token_type: str = "Bearer"  # noqa: S105
    expires_at: datetime | None = None
    refresh_expires_at: datetime | None = None
    scopes: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class SocialProfileCandidate:
    platform_account_id: str
    account_type: AccountType
    username: str
    display_name: str
    profile_image_url: str | None = None
    page_access_token: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class PublishOutcome:
    success: bool
    external_post_id: str | None = None
    external_post_url: str | None = None
    provider_request_id: str | None = None
    http_status: int | None = None
    ambiguous: bool = False
    retryable: bool = False
    retry_after_seconds: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    manual_share_data: dict[str, Any] | None = None
    creation_id: str | None = None
    processing_pending: bool = False
    status_message: str | None = None
    provider_upload_status: str | None = None
    provider_processing_status: str | None = None
    provider_visibility_status: str | None = None
    upload_progress_pct: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class AnalyticsOutcome:
    supported: bool
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    views: int | None = None
    impressions: int | None = None
    reach: int | None = None
    engagement: int | None = None
    unsupported_reason: str | None = None
    saves: int | None = None
    reposts: int | None = None
    total_interactions: int | None = None
    interactions_is_calculated: bool = False
    interactions_included_metrics: list[str] = field(default_factory=list)
    profile_visits: int | None = None
    follows: int | None = None
    profile_activity: int | None = None
    profile_activity_breakdown: dict[str, int] = field(default_factory=dict)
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
    engaged_views: int | None = None
    video_3s_views: int | None = None
    reactions_breakdown: dict[str, int] = field(default_factory=dict)
    daily_metrics: list[dict[str, Any]] = field(default_factory=list)
    processing_delay_note: str | None = None
    views_breakdown: dict[str, int] | None = None
    interactions_breakdown: dict[str, int] | None = None
    top_sources_of_views: list[dict[str, Any]] = field(default_factory=list)
    audience_demographics: dict[str, Any] | None = None
    metric_availability: dict[str, dict[str, Any]] = field(default_factory=dict)
    provider_media: dict[str, Any] = field(default_factory=dict)
    provider_ids: dict[str, Any] = field(default_factory=dict)
    story_status: str | None = None
    data_source: str = "meta_graph_api"
    provider_api_version: str = "v22.0"
    error_code: str | None = None
    permission_required: list[str] = field(default_factory=list)
    verified_scopes: list[str] | None = None
    temporary_failure: bool = False
    preserve_cached_on_failure: bool = False
    external_post_deleted: bool = False


class BaseSocialAdapter(ABC):
    """Common interface for all social media publishing platform adapters."""

    platform: SocialPlatform

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    @property
    def capabilities(self) -> PlatformCapabilities:
        return PLATFORM_CAPABILITIES[self.platform]

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True when required client credentials are present."""

    def ensure_configured(self) -> None:
        if not self.is_configured():
            raise ExternalProviderException(
                message=f"Integration '{self.platform.value}' is not configured with developer credentials.",
                code=ErrorCode.PROVIDER_UNCONFIGURED,
                status_code=503,
            )

    @abstractmethod
    def get_authorization_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        code_challenge: str | None = None,
    ) -> str:
        """Build official provider OAuth authorization URL."""

    @abstractmethod
    async def exchange_authorization_code(
        self,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str | None = None,
    ) -> OAuthTokenBundle:
        """Exchange authorization code for OAuth tokens."""

    @abstractmethod
    async def fetch_account_profile(self, access_token: str) -> SocialProfileCandidate:
        """Fetch primary authenticated account profile."""

    @abstractmethod
    async def fetch_available_accounts(self, access_token: str) -> list[SocialProfileCandidate]:
        """List connectable destination accounts (Pages, Channels, Business accounts)."""

    async def refresh_access_token(self, refresh_token: str) -> OAuthTokenBundle:
        """Async token refresh (raises UnsupportedFeatureException if provider does not issue refresh tokens)."""
        raise UnsupportedFeatureException(
            message=f"{self.capabilities.display_name} does not support standard refresh_token renewal; reconnect may be required."
        )

    def refresh_access_token_sync(self, refresh_token: str) -> OAuthTokenBundle:
        """Synchronous token refresh for Celery workers."""
        raise UnsupportedFeatureException(
            message=f"{self.capabilities.display_name} does not support standard refresh_token renewal; reconnect may be required."
        )

    @abstractmethod
    async def validate_connection(
        self, access_token: str, account: dict[str, Any]
    ) -> tuple[bool, str | None]:
        """Validate stored credentials against provider API without modifying state."""

    async def fetch_granted_scopes(self, access_token: str) -> list[str] | None:
        """Query live granted permissions for an existing token when supported by provider."""
        return None

    async def revoke_connection(self, access_token: str) -> bool:
        """Attempt remote token revocation when supported by provider."""
        return False

    def validate_post(
        self,
        *,
        variant: dict[str, Any],
        media_items: list[dict[str, Any]],
        account: dict[str, Any],
    ) -> tuple[list[str], list[str]]:
        """Validate variant text and media rules against official platform constraints."""
        errors: list[str] = []
        warnings: list[str] = []
        caps = self.capabilities

        account_type = account.get("account_type")
        if account_type and account_type not in [t.value for t in caps.supported_account_types]:
            errors.append(
                f"Account type '{account_type}' is not supported for API publishing on {caps.display_name}."
            )

        caption = (variant.get("caption") or "").strip()
        hashtags = variant.get("hashtags") or []
        if len(caption) > caps.max_text_length:
            errors.append(
                f"Text exceeds {caps.display_name} limit ({len(caption)}/{caps.max_text_length} characters)."
            )
        if len(hashtags) > caps.max_hashtags:
            errors.append(f"Too many hashtags ({len(hashtags)}/{caps.max_hashtags} max).")

        images = [m for m in media_items if m.get("media_type") == MediaType.IMAGE]
        videos = [m for m in media_items if m.get("media_type") == MediaType.VIDEO]
        documents = [m for m in media_items if m.get("media_type") == MediaType.DOCUMENT]
        audios = [m for m in media_items if m.get("media_type") == MediaType.AUDIO]

        if documents and self.platform not in (
            SocialPlatform.WHATSAPP,
            SocialPlatform.TELEGRAM,
            SocialPlatform.LINKEDIN,
        ):
            errors.append(f"{caps.display_name} does not support document attachments.")
        if audios and self.platform not in (SocialPlatform.WHATSAPP, SocialPlatform.TELEGRAM):
            errors.append(f"{caps.display_name} does not support audio attachments.")

        if not media_items and not caps.supports_text_only:
            errors.append(
                f"{caps.display_name} requires media and does not support text-only posts."
            )
        if images and not caps.supports_image:
            errors.append(f"{caps.display_name} API does not support image-only posts.")
        if videos and not caps.supports_video:
            errors.append(f"{caps.display_name} does not support video posts.")
        if len(images) > caps.max_images:
            errors.append(f"{caps.display_name} allows at most {caps.max_images} images.")
        if len(videos) > caps.max_videos:
            errors.append(f"{caps.display_name} allows at most {caps.max_videos} video.")
        if images and videos and self.platform == SocialPlatform.X:
            errors.append(
                "X posts cannot mix videos and multiple images in standard single-tweet format."
            )

        for item in media_items:
            if item.get("status") != "ready":
                errors.append(
                    f"Media '{item.get('filename', item.get('_id'))}' is not ready for publishing."
                )

        return errors, warnings

    def build_manual_share_data(self, *, snapshot: dict[str, Any], reason: str) -> dict[str, Any]:
        """Provide manual sharing payload when provider blocks or lacks API support."""
        return {
            "platform": self.platform.value,
            "reason": reason,
            "caption": snapshot.get("caption", ""),
            "title": snapshot.get("title"),
            "hashtags": snapshot.get("hashtags", []),
            "media_urls": [
                m.get("download_url") for m in snapshot.get("media", []) if m.get("download_url")
            ],
        }

    def upload_media_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        media_items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Upload or register media assets before publish when required by platform."""
        return media_items

    @abstractmethod
    def publish_post_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        snapshot: dict[str, Any],
        uploaded_media: list[dict[str, Any]],
    ) -> PublishOutcome:
        """Execute final post publication synchronously inside Celery worker."""

    def fetch_post_status_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
    ) -> dict[str, Any]:
        """Fetch external post existence/state carefully distinguishing deletions from auth/transient errors."""
        return {
            "supported": self.capabilities.supports_status_check,
            "exists": None,
            "state": "unsupported",
            "reason": None,
        }

    def verify_publish_status_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        snapshot: dict[str, Any],
        external_post_id: str | None,
        creation_id: str | None = None,
    ) -> PublishOutcome:
        """Verify provider processing/visibility state for an uploaded or created publication without re-uploading."""
        if not external_post_id:
            return PublishOutcome(
                success=False,
                error_code="MISSING_EXTERNAL_POST_ID",
                error_message=f"{self.capabilities.display_name} publication identifier is missing.",
            )
        if not self.capabilities.supports_status_check:
            return PublishOutcome(
                success=True,
                processing_pending=False,
                external_post_id=external_post_id,
                status_message=f"Published successfully on {self.capabilities.display_name}.",
            )
        status_info = self.fetch_post_status_sync(
            access_token=access_token,
            account=account,
            external_post_id=external_post_id,
        )
        state = str(status_info.get("state") or "")
        exists = status_info.get("exists")
        if exists is True or state == "published":
            return PublishOutcome(
                success=True,
                processing_pending=False,
                external_post_id=external_post_id,
                external_post_url=status_info.get("permalink_url") or status_info.get("permalink"),
                status_message=f"Published successfully on {self.capabilities.display_name}.",
            )
        if state in ("synchronization_failed",):
            return PublishOutcome(
                success=True,
                processing_pending=True,
                external_post_id=external_post_id,
                retryable=True,
                status_message=status_info.get("reason")
                or f"Verifying publication status on {self.capabilities.display_name}...",
            )
        if exists is False or state == "deleted_externally":
            return PublishOutcome(
                success=False,
                retryable=False,
                external_post_id=external_post_id,
                error_code=status_info.get("error_code") or "PROVIDER_POST_NOT_FOUND",
                error_message=status_info.get("reason")
                or f"Publication could not be confirmed on {self.capabilities.display_name}.",
            )
        if state in ("account_disconnected", "permission_required"):
            return PublishOutcome(
                success=False,
                retryable=False,
                external_post_id=external_post_id,
                error_code=status_info.get("error_code") or state.upper(),
                error_message=status_info.get("reason") or "Account authorization verification failed.",
            )
        return PublishOutcome(
            success=True,
            processing_pending=False,
            external_post_id=external_post_id,
            external_post_url=status_info.get("permalink_url") or status_info.get("permalink"),
            status_message=f"Published successfully on {self.capabilities.display_name}.",
        )

    def delete_post_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
        post_format: str | None = None,
    ) -> dict[str, Any]:
        """Delete a published post via official provider API when supported."""
        return {
            "supported": False,
            "success": False,
            "error_code": "DELETE_UNSUPPORTED",
            "message": (
                f"{self.capabilities.display_name} does not support deleting published posts via its official API. "
                "Please open the original post and delete it manually."
            ),
        }

    async def fetch_analytics(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
        post_format: str | None = None,
        published_at: datetime | None = None,
    ) -> AnalyticsOutcome:
        """Fetch engagement metrics where officially supported by provider."""
        return AnalyticsOutcome(
            supported=False,
            unsupported_reason=f"Analytics are not accessible for {self.capabilities.display_name}.",
        )

    @staticmethod
    def _extract_retry_after(response: httpx.Response) -> int | None:
        header = response.headers.get("Retry-After")
        if header and header.isdigit():
            return int(header)
        return None

    @staticmethod
    def is_public_media_url(url: str | None) -> bool:
        """Return True only when url is HTTPS and points to a public non-localhost host."""
        if not url or not isinstance(url, str):
            return False
        parsed = urlparse(url.strip())
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            return False
        host = parsed.hostname.lower().strip("[]")
        if host in {"localhost", "127.0.0.1", "0.0.0.0"} or host.endswith(".local"):  # noqa: S104
            return False
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                return False
        except ValueError:
            pass
        return True
