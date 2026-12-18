from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx

from app.core.constants import ErrorCode
from app.core.exceptions import ExternalProviderException
from app.enums.media import MediaType
from app.enums.social import AccountType, SocialPlatform
from app.integrations.base import (
    AnalyticsOutcome,
    BaseSocialAdapter,
    OAuthTokenBundle,
    PublishOutcome,
    SocialProfileCandidate,
)
from app.utils.time import utc_now

_PINTEREST_SCOPES = [
    "user_accounts:read",
    "boards:read",
    "boards:write",
    "pins:read",
    "pins:write",
]


class PinterestAdapter(BaseSocialAdapter):
    """Pinterest API v5 adapter (kept disabled until trial access approval & client secret)."""

    platform = SocialPlatform.PINTEREST

    def is_configured(self) -> bool:
        return bool(
            self.settings.PINTEREST_ENABLED
            and self.settings.PINTEREST_CLIENT_ID
            and self.settings.PINTEREST_CLIENT_SECRET
        )

    def ensure_configured(self) -> None:
        if not self.is_configured():
            raise ExternalProviderException(
                message=(
                    "Pinterest integration is disabled or pending trial access approval and "
                    "PINTEREST_CLIENT_SECRET configuration."
                ),
                code=ErrorCode.PROVIDER_UNCONFIGURED,
                status_code=503,
            )

    def get_authorization_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        code_challenge: str | None = None,
    ) -> str:
        self.ensure_configured()
        params = {
            "client_id": self.settings.PINTEREST_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": ",".join(_PINTEREST_SCOPES),
            "state": state,
        }
        return f"https://www.pinterest.com/oauth/?{urlencode(params)}"

    async def exchange_authorization_code(
        self,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str | None = None,
    ) -> OAuthTokenBundle:
        self.ensure_configured()
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://api.pinterest.com/v5/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                },
                auth=(self.settings.PINTEREST_CLIENT_ID, self.settings.PINTEREST_CLIENT_SECRET),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(
                    message="Pinterest OAuth token exchange failed.",
                    details={"status": resp.status_code},
                )
            data = resp.json()

        expires_in = int(data.get("expires_in", 2592000))
        refresh_expires_in = data.get("refresh_token_expires_in")
        return OAuthTokenBundle(
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token"),
            token_type=data.get("token_type", "bearer"),
            expires_at=utc_now() + timedelta(seconds=expires_in),
            refresh_expires_at=(
                utc_now() + timedelta(seconds=int(refresh_expires_in))
                if refresh_expires_in
                else None
            ),
            scopes=str(data.get("scope", "")).split(),
            raw=data,
        )

    async def refresh_access_token(self, refresh_token: str) -> OAuthTokenBundle:
        self.ensure_configured()
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://api.pinterest.com/v5/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": refresh_token},
                auth=(self.settings.PINTEREST_CLIENT_ID, self.settings.PINTEREST_CLIENT_SECRET),
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(message="Pinterest token refresh failed.")
            data = resp.json()
        return OAuthTokenBundle(
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token") or refresh_token,
            expires_at=utc_now() + timedelta(seconds=int(data.get("expires_in", 2592000))),
            raw=data,
        )

    def refresh_access_token_sync(self, refresh_token: str) -> OAuthTokenBundle:
        self.ensure_configured()
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(
                "https://api.pinterest.com/v5/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": refresh_token},
                auth=(self.settings.PINTEREST_CLIENT_ID, self.settings.PINTEREST_CLIENT_SECRET),
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(message="Pinterest token refresh failed.")
            data = resp.json()
        return OAuthTokenBundle(
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token") or refresh_token,
            expires_at=utc_now() + timedelta(seconds=int(data.get("expires_in", 2592000))),
            raw=data,
        )

    async def fetch_account_profile(self, access_token: str) -> SocialProfileCandidate:
        self.ensure_configured()
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                "https://api.pinterest.com/v5/user_account",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(message="Failed to fetch Pinterest user account.")
            data = resp.json()
        username = str(data.get("username") or data.get("id") or "pinterest_user")
        return SocialProfileCandidate(
            platform_account_id=str(data.get("id") or username),
            account_type=AccountType.PINTEREST_ACCOUNT,
            username=username,
            display_name=str(data.get("business_name") or username),
            profile_image_url=data.get("profile_image"),
            metadata={"account_type": data.get("account_type")},
        )

    async def fetch_available_accounts(self, access_token: str) -> list[SocialProfileCandidate]:
        return [await self.fetch_account_profile(access_token)]

    async def validate_connection(
        self, access_token: str, account: dict[str, Any]
    ) -> tuple[bool, str | None]:
        if not self.is_configured():
            return False, "Pinterest integration is pending approval."
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                "https://api.pinterest.com/v5/user_account",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        if resp.status_code == 200:
            return True, None
        return False, f"Pinterest API returned status {resp.status_code}."

    async def list_boards(self, access_token: str) -> list[dict[str, Any]]:
        self.ensure_configured()
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                "https://api.pinterest.com/v5/boards",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(
                    message="Failed to list Pinterest boards.",
                    details={"status": resp.status_code},
                )
            return list(resp.json().get("items", []))

    async def create_board(
        self, access_token: str, *, name: str, description: str = "", privacy: str = "PROTECTED"
    ) -> dict[str, Any]:
        self.ensure_configured()
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://api.pinterest.com/v5/boards",
                headers={"Authorization": f"Bearer {access_token}"},
                json={"name": name, "description": description, "privacy": privacy},
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(
                    message="Failed to create Pinterest board.",
                    details={"status": resp.status_code},
                )
            return dict(resp.json())

    async def list_board_sections(
        self, access_token: str, *, board_id: str
    ) -> list[dict[str, Any]]:
        self.ensure_configured()
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"https://api.pinterest.com/v5/boards/{board_id}/sections",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(
                    message="Failed to list Pinterest board sections.",
                    details={"status": resp.status_code},
                )
            return list(resp.json().get("items", []))

    def validate_post(
        self,
        *,
        variant: dict[str, Any],
        media_items: list[dict[str, Any]],
        account: dict[str, Any],
    ) -> tuple[list[str], list[str]]:
        errors, warnings = super().validate_post(
            variant=variant, media_items=media_items, account=account
        )
        board_id = (
            variant.get("board_id") or (account.get("metadata") or {}).get("default_board_id") or ""
        ).strip()
        if not board_id:
            errors.append("Pinterest Pins require selecting a target board.")
        title = (variant.get("title") or "").strip()
        if title and len(title) > 100:
            errors.append(f"Pinterest Pin title exceeds 100 characters ({len(title)}/100).")
        link_url = (variant.get("link_url") or "").strip()
        if link_url and not (link_url.startswith("http://") or link_url.startswith("https://")):
            errors.append("Pinterest destination URL must be a valid http:// or https:// link.")
        alt_text = (variant.get("alt_text") or "").strip()
        if alt_text and len(alt_text) > 500:
            errors.append("Pinterest Pin alt text cannot exceed 500 characters.")
        if len(media_items) > 1:
            errors.append("Standard Pinterest Pins support exactly 1 image or 1 video.")
        ctype = str(variant.get("content_type") or "").lower().strip()
        if ctype in {"story", "text"}:
            errors.append(f"Pinterest Pins require image or video media; '{ctype}' format is not supported.")
        if ctype == "video_pin" and media_items and media_items[0].get("media_type") != MediaType.VIDEO:
            errors.append("Pinterest Video Pins require a video file.")
        elif ctype == "image_pin" and media_items and media_items[0].get("media_type") != MediaType.IMAGE:
            errors.append("Pinterest Image Pins require an image file.")
        return errors, warnings

    def upload_media_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        media_items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if not media_items:
            return []
        import time

        uploaded: list[dict[str, Any]] = []
        with httpx.Client(timeout=120.0) as client:
            for item in media_items:
                if item.get("media_type") != MediaType.VIDEO:
                    uploaded.append(item)
                    continue
                if not item.get("download_url"):
                    uploaded.append(item)
                    continue
                reg_resp = client.post(
                    "https://api.pinterest.com/v5/media",
                    headers={"Authorization": f"Bearer {access_token}"},
                    json={"media_type": "video"},
                )
                if reg_resp.status_code >= 400:
                    raise ExternalProviderException(
                        message="Pinterest video upload registration failed.",
                        details={"status": reg_resp.status_code},
                    )
                reg = reg_resp.json()
                media_id = str(reg.get("media_id") or "")
                upload_url = reg.get("upload_url")
                upload_params = reg.get("upload_parameters") or {}
                if upload_url:
                    dl_resp = client.get(item["download_url"])
                    dl_resp.raise_for_status()
                    up_resp = client.post(
                        upload_url,
                        data=upload_params,
                        files={"file": (item.get("filename", "video.mp4"), dl_resp.content, item.get("mime_type", "video/mp4"))},
                    )
                    if up_resp.status_code >= 400:
                        raise ExternalProviderException(
                            message="Pinterest video binary upload failed.",
                            details={"status": up_resp.status_code},
                        )
                for _ in range(15):
                    st_resp = client.get(
                        f"https://api.pinterest.com/v5/media/{media_id}",
                        headers={"Authorization": f"Bearer {access_token}"},
                    )
                    if st_resp.status_code >= 400:
                        break
                    status_val = str(st_resp.json().get("status") or "").lower()
                    if status_val == "succeeded":
                        break
                    if status_val == "failed":
                        raise ExternalProviderException(
                            message="Pinterest failed to process uploaded video."
                        )
                    time.sleep(2)
                uploaded.append({**item, "pinterest_video_id": media_id})
        return uploaded

    def publish_post_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        snapshot: dict[str, Any],
        uploaded_media: list[dict[str, Any]],
    ) -> PublishOutcome:
        if not self.is_configured():
            return PublishOutcome(
                success=False,
                error_code=ErrorCode.PROVIDER_UNCONFIGURED,
                error_message="Pinterest publishing is disabled pending trial access approval.",
                manual_share_data=self.build_manual_share_data(
                    snapshot=snapshot,
                    reason="Pinterest trial access approval pending.",
                ),
            )
        if not uploaded_media:
            return PublishOutcome(
                success=False,
                error_code="UNSUPPORTED_OPERATION",
                error_message="Pinterest Pins require an image or video.",
            )

        board_id = snapshot.get("board_id") or account.get("metadata", {}).get("default_board_id")
        if not board_id:
            return PublishOutcome(
                success=False,
                error_code="PINTEREST_BOARD_REQUIRED",
                error_message="A target Pinterest board_id is required to create a Pin.",
            )

        item = uploaded_media[0]
        if item.get("media_type") == MediaType.IMAGE:
            img_url = str(item.get("download_url") or "")
            if not self.is_public_media_url(img_url):
                return PublishOutcome(
                    success=False,
                    retryable=False,
                    error_code="MEDIA_URL_NOT_PUBLIC",
                    error_message="Pinterest image_url Pins require a publicly reachable HTTPS URL.",
                )
            media_source: dict[str, Any] = {"source_type": "image_url", "url": img_url}
        else:
            video_id = item.get("pinterest_video_id")
            if not video_id:
                return PublishOutcome(
                    success=False,
                    retryable=False,
                    error_code="PINTEREST_VIDEO_UPLOAD_REQUIRED",
                    error_message="Pinterest video Pins require an uploaded Pinterest media_id.",
                )
            media_source = {"source_type": "video_id", "media_id": str(video_id)}
            if snapshot.get("cover_download_url") and self.is_public_media_url(
                str(snapshot["cover_download_url"])
            ):
                media_source["cover_image_url"] = str(snapshot["cover_download_url"])
            elif snapshot.get("thumb_offset_ms") is not None:
                media_source["cover_image_key_frame_time_ms"] = int(snapshot["thumb_offset_ms"])

        body: dict[str, Any] = {
            "board_id": board_id,
            "title": (snapshot.get("title") or "")[:100],
            "description": (snapshot.get("caption") or "")[:500],
            "media_source": media_source,
        }
        if snapshot.get("board_section_id"):
            body["board_section_id"] = str(snapshot["board_section_id"])
        if snapshot.get("link_url"):
            body["link"] = str(snapshot["link_url"]).strip()
        if snapshot.get("alt_text"):
            body["alt_text"] = str(snapshot["alt_text"]).strip()[:500]
        try:
            with httpx.Client(timeout=20.0) as client:
                resp = client.post(
                    "https://api.pinterest.com/v5/pins",
                    headers={"Authorization": f"Bearer {access_token}"},
                    json=body,
                )
        except (httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
            return PublishOutcome(
                success=False,
                ambiguous=True,
                error_code="PROVIDER_RESPONSE_LOST",
                error_message=f"Pinterest Pin creation timed out: {exc}",
            )
        except httpx.RequestError as exc:
            return PublishOutcome(
                success=False,
                retryable=True,
                error_code="NETWORK_ERROR",
                error_message=f"Network error contacting Pinterest: {exc}",
            )

        if resp.status_code == 429 or resp.status_code >= 500:
            return PublishOutcome(
                success=False,
                http_status=resp.status_code,
                retryable=True,
                retry_after_seconds=self._extract_retry_after(resp),
                error_code="PINTEREST_TRANSIENT_ERROR",
                error_message=f"Pinterest transient error ({resp.status_code}).",
            )
        if resp.status_code >= 400:
            return PublishOutcome(
                success=False,
                http_status=resp.status_code,
                retryable=False,
                error_code="PINTEREST_PUBLISH_REJECTED",
                error_message=resp.text[:300],
            )
        pin_id = str(resp.json().get("id", ""))
        return PublishOutcome(
            success=True,
            external_post_id=pin_id,
            external_post_url=f"https://www.pinterest.com/pin/{pin_id}/" if pin_id else None,
            http_status=resp.status_code,
        )

    def fetch_post_status_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
    ) -> dict[str, Any]:
        if not self.is_configured():
            return {"supported": False, "exists": None, "state": "unsupported"}
        try:
            with httpx.Client(timeout=12.0) as client:
                resp = client.get(
                    f"https://api.pinterest.com/v5/pins/{external_post_id}",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
        except httpx.RequestError as exc:
            return {
                "supported": True,
                "exists": None,
                "state": "synchronization_failed",
                "error_code": "NETWORK_ERROR",
                "reason": f"Network error checking Pinterest Pin: {exc}",
            }

        if resp.status_code == 200:
            return {"supported": True, "exists": True, "state": "published"}
        if resp.status_code == 404:
            return {
                "supported": True,
                "exists": False,
                "state": "deleted_externally",
                "reason": "Pinterest Pin returned 404 and appears deleted.",
            }
        if resp.status_code == 401:
            return {
                "supported": True,
                "exists": None,
                "state": "account_disconnected",
                "error_code": "PINTEREST_TOKEN_EXPIRED",
                "reason": "Pinterest token expired. Reconnect your account.",
            }
        if resp.status_code == 403:
            return {
                "supported": True,
                "exists": None,
                "state": "permission_required",
                "error_code": "PINTEREST_PERMISSION_DENIED",
                "reason": "Pinterest pins:read permission missing.",
            }
        return {
            "supported": True,
            "exists": None,
            "state": "synchronization_failed",
            "http_status": resp.status_code,
            "reason": f"Pinterest API returned HTTP {resp.status_code}.",
        }

    def delete_post_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
        post_format: str | None = None,
    ) -> dict[str, Any]:
        if not self.is_configured():
            return {
                "supported": False,
                "success": False,
                "error_code": "PROVIDER_UNCONFIGURED",
                "message": "Pinterest integration is currently disabled or unconfigured.",
            }
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.delete(
                    f"https://api.pinterest.com/v5/pins/{external_post_id}",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
        except httpx.RequestError as exc:
            return {
                "supported": True,
                "success": False,
                "error_code": "NETWORK_ERROR",
                "message": f"Network error contacting Pinterest while deleting Pin: {exc}",
            }

        if resp.status_code in (200, 204):
            return {"supported": True, "success": True, "http_status": resp.status_code}
        if resp.status_code == 404:
            return {
                "supported": True,
                "success": False,
                "already_deleted": True,
                "error_code": "PUBLICATION_NOT_FOUND",
                "message": "Pinterest Pin no longer exists or was already deleted.",
            }
        if resp.status_code == 401:
            return {
                "supported": True,
                "success": False,
                "error_code": "PINTEREST_TOKEN_EXPIRED",
                "message": "Pinterest token expired. Reconnect account before deleting.",
            }
        if resp.status_code == 403:
            return {
                "supported": True,
                "success": False,
                "error_code": "PINTEREST_PERMISSION_DENIED",
                "permission_required": ["pins:write"],
                "message": "Pinterest Pin deletion requires pins:write scope.",
            }
        return {
            "supported": True,
            "success": False,
            "error_code": "PINTEREST_DELETE_FAILED",
            "message": f"Pinterest deletion failed ({resp.status_code}): {resp.text[:240]}",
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
        if not self.is_configured():
            return AnalyticsOutcome(
                supported=False,
                unsupported_reason="Pinterest analytics are disabled while trial access is pending.",
                data_source="pinterest_api_v5",
                provider_api_version="v5",
            )
        end_dt = utc_now().date()
        start_dt = end_dt - timedelta(days=30)
        is_video = (post_format or "").lower().strip() == "video"
        metric_types = (
            "IMPRESSION,SAVE,PIN_CLICK,OUTBOUND_CLICK,VIDEO_MRC_VIEW,VIDEO_V50_WATCH_TIME"
            if is_video
            else "IMPRESSION,SAVE,PIN_CLICK,OUTBOUND_CLICK"
        )
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(
                    f"https://api.pinterest.com/v5/pins/{external_post_id}/analytics",
                    params={
                        "start_date": start_dt.isoformat(),
                        "end_date": end_dt.isoformat(),
                        "metric_types": metric_types,
                    },
                    headers={"Authorization": f"Bearer {access_token}"},
                )
        except httpx.RequestError as exc:
            return AnalyticsOutcome(
                supported=False,
                error_code="NETWORK_ERROR",
                unsupported_reason=f"Network error contacting Pinterest Analytics: {exc}",
                temporary_failure=True,
                preserve_cached_on_failure=True,
                data_source="pinterest_api_v5",
                provider_api_version="v5",
            )
        if resp.status_code == 401:
            return AnalyticsOutcome(
                supported=False,
                error_code="PINTEREST_TOKEN_EXPIRED",
                unsupported_reason="Pinterest access token expired. Reconnect your account.",
                preserve_cached_on_failure=True,
                data_source="pinterest_api_v5",
                provider_api_version="v5",
            )
        if resp.status_code == 403:
            return AnalyticsOutcome(
                supported=False,
                error_code="PINTEREST_PERMISSION_REQUIRED",
                permission_required=["pins:read"],
                unsupported_reason="Pinterest Pin analytics require pins:read permission.",
                preserve_cached_on_failure=True,
                data_source="pinterest_api_v5",
                provider_api_version="v5",
            )
        if resp.status_code == 404:
            return AnalyticsOutcome(
                supported=False,
                external_post_deleted=True,
                error_code="PUBLICATION_DELETED_EXTERNALLY",
                unsupported_reason="Pinterest Pin was not found and appears deleted.",
                preserve_cached_on_failure=True,
                data_source="pinterest_api_v5",
                provider_api_version="v5",
            )
        if resp.status_code == 429 or resp.status_code >= 500:
            return AnalyticsOutcome(
                supported=False,
                error_code="PINTEREST_TRANSIENT_ERROR",
                unsupported_reason=f"Temporary Pinterest API error ({resp.status_code}).",
                temporary_failure=True,
                preserve_cached_on_failure=True,
                data_source="pinterest_api_v5",
                provider_api_version="v5",
            )
        if resp.status_code >= 400:
            return AnalyticsOutcome(
                supported=False,
                unsupported_reason=f"Pinterest Pin analytics returned status {resp.status_code}.",
                preserve_cached_on_failure=True,
                data_source="pinterest_api_v5",
                provider_api_version="v5",
            )
        payload = resp.json()
        all_block = payload.get("all") or {}
        summary = all_block.get("summary_metrics") or {}
        daily_raw = all_block.get("daily_metrics") or []
        daily_metrics: list[dict[str, Any]] = []
        for row in daily_raw:
            metrics_row = row.get("metrics") or {}
            if row.get("date"):
                daily_metrics.append(
                    {
                        "day": row["date"],
                        "impressions": metrics_row.get("IMPRESSION"),
                        "saves": metrics_row.get("SAVE"),
                        "pin_clicks": metrics_row.get("PIN_CLICK"),
                        "outbound_clicks": metrics_row.get("OUTBOUND_CLICK"),
                    }
                )
        impressions = summary.get("IMPRESSION")
        saves = summary.get("SAVE")
        pin_clicks = summary.get("PIN_CLICK")
        outbound_clicks = summary.get("OUTBOUND_CLICK")
        video_views = summary.get("VIDEO_MRC_VIEW")
        clicks = (
            sum(v for v in (pin_clicks, outbound_clicks) if isinstance(v, int))
            if any(isinstance(v, int) for v in (pin_clicks, outbound_clicks))
            else None
        )
        eng_pairs = [
            ("saves", saves),
            ("pin_clicks", pin_clicks),
            ("outbound_clicks", outbound_clicks),
        ]
        included = [k for k, v in eng_pairs if isinstance(v, int)]
        missing_eng = [k for k, v in eng_pairs if not isinstance(v, int)]
        engagement = sum(v for _, v in eng_pairs if isinstance(v, int)) if included else None
        return AnalyticsOutcome(
            supported=True,
            impressions=impressions,
            views=video_views,
            saves=saves,
            clicks=clicks,
            pin_clicks=pin_clicks,
            outbound_clicks=outbound_clicks,
            engagement=engagement,
            total_interactions=engagement,
            interactions_is_calculated=bool(included and missing_eng),
            interactions_included_metrics=included,
            daily_metrics=daily_metrics,
            metric_availability={
                "impressions": {"status": "available" if impressions is not None else "unavailable"},
                "saves": {"status": "available" if saves is not None else "unavailable"},
                "pin_clicks": {"status": "available" if pin_clicks is not None else "unavailable"},
                "outbound_clicks": {"status": "available" if outbound_clicks is not None else "unavailable"},
                **({"views": {"status": "available" if video_views is not None else "unavailable"}} if is_video else {}),
            },
            data_source="pinterest_api_v5",
            provider_api_version="v5",
        )
