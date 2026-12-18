import asyncio
import json
import time
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
from app.core.constants import (
    IG_ALLOWED_IMAGE_MIMES,
    IG_ALLOWED_VIDEO_MIMES,
    IG_CAPTION_MAX_CHARS,
    IG_IMAGE_MAX_BYTES,
    IG_MAX_ASPECT_RATIO,
    IG_MIN_ASPECT_RATIO,
    IG_REEL_MAX_DURATION_SECONDS,
    IG_REEL_MIN_DURATION_SECONDS,
    IG_STORY_MAX_DURATION_SECONDS,
)
from app.core.exceptions import ExternalProviderException, UnsupportedFeatureException
from app.core.logging import get_logger
from app.enums.media import MediaType
from app.enums.social import AccountType, SocialPlatform
from app.integrations.base import (
    AnalyticsOutcome,
    BaseSocialAdapter,
    OAuthTokenBundle,
    PublishOutcome,
    SocialProfileCandidate,
)
from app.integrations.meta_common import (
    build_meta_failure_outcome,
    build_public_media_url_failure,
    classify_meta_post_status_response,
    parse_meta_graph_error,
)
from app.utils.time import utc_now

logger = get_logger(__name__)


def build_instagram_capabilities(
    account: dict[str, Any], *, api_version: str = "v22.0"
) -> dict[str, Any]:
    """Compute real Graph API capabilities for one connected Instagram account."""
    status = str(account.get("status") or "connected").lower()
    account_type = str(account.get("account_type") or AccountType.INSTAGRAM_BUSINESS.value).lower()
    scopes = {str(s) for s in (account.get("scopes") or []) if s}
    has_publish = status == "connected" and (
        not scopes or bool(scopes.intersection({"instagram_content_publish", "instagram_business_content_publish"}))
    )
    has_comments = status == "connected" and (
        not scopes or bool(scopes.intersection({"instagram_manage_comments", "instagram_business_manage_comments"}))
    )
    has_insights = status == "connected" and (
        not scopes or bool(scopes.intersection({"instagram_manage_insights", "instagram_business_manage_insights"}))
    )
    return {
        "api_version": api_version,
        "auth_method": (account.get("metadata") or {}).get("auth_method") or "unified_login",
        "account_type": account_type,
        "can_publish_feed": has_publish,
        "can_publish_carousel": has_publish,
        "can_publish_reel": has_publish,
        "can_publish_story": has_publish and account_type == AccountType.INSTAGRAM_BUSINESS.value,
        "story_creator_warning": account_type == AccountType.INSTAGRAM_CREATOR.value,
        "can_manage_comments": has_comments,
        "supports_first_comment": has_comments,
        "supports_disable_comments": has_comments,
        "supports_collaborators": has_publish,
        "max_collaborators": 3,
        "supports_ai_label": has_publish,
        "supports_alt_text": has_publish,
        "supports_reel_cover": has_publish,
        "supports_share_to_feed": has_publish,
        "supports_location_id": has_publish,
        "supports_hide_like_counts": False,
        "supports_auto_share_to_facebook": False,
        "supports_insights": has_insights,
    }


def _compose_caption_with_hashtags(caption: str, hashtags: list[str] | None) -> str:
    base = (caption or "").strip()
    if not hashtags:
        return base
    seen: set[str] = set()
    cleaned_tags: list[str] = []
    for raw in hashtags:
        t = str(raw).strip()
        if not t:
            continue
        tag = t if t.startswith("#") else f"#{t}"
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned_tags.append(tag)
    if not cleaned_tags:
        return base
    missing = [tag for tag in cleaned_tags if tag.lower() not in base.lower()]
    if not missing:
        return base
    tag_str = " ".join(missing)
    return f"{base}\n\n{tag_str}".strip() if base else tag_str


class InstagramAdapter(BaseSocialAdapter):
    """Official Meta Instagram API with Unified Login adapter for Professional accounts."""

    platform = SocialPlatform.INSTAGRAM

    def _app_id(self) -> str:
        return self.settings.INSTAGRAM_APP_ID

    def _app_secret(self) -> str:
        return self.settings.INSTAGRAM_APP_SECRET

    def _graph_url(self, path: str, *, auth_method: str | None = None) -> str:
        ver = self.settings.META_GRAPH_VERSION or "v22.0"
        host = (
            "https://graph.instagram.com"
            if auth_method == "instagram_login"
            else "https://graph.facebook.com"
        )
        return f"{host}/{ver}/{path.lstrip('/')}"

    def is_configured(self) -> bool:
        ok, _ = self.settings.validate_platform_config(self.platform.value)
        return ok

    def get_authorization_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        code_challenge: str | None = None,
        auth_type: str | None = None,
    ) -> str:
        self.ensure_configured()
        params = {
            "client_id": self._app_id(),
            "config_id": self.settings.INSTAGRAM_CONFIG_ID,
            "display": "popup",
            "override_default_response_type": "true",
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "prompt": "login",
            "state": state,
        }
        if auth_type:
            params["auth_type"] = auth_type
        return f"https://www.facebook.com/dialog/oauth?{urlencode(params)}"

    async def fetch_granted_scopes(
        self,
        access_token: str,
        *,
        client: httpx.AsyncClient | None = None,
        auth_method: str | None = None,
    ) -> list[str] | None:
        """Query Meta Graph API for live granted permissions on an Instagram access token."""
        if auth_method == "instagram_login":
            # Instagram Login tokens target graph.instagram.com and do not expose /me/permissions.
            return None

        async def _query(c: httpx.AsyncClient) -> list[str] | None:
            try:
                perm_resp = await c.get(
                    self._graph_url("me/permissions"),
                    params={"access_token": access_token},
                )
                if perm_resp.status_code == 200:
                    parsed = [
                        str(item["permission"]).strip()
                        for item in (perm_resp.json() or {}).get("data", [])
                        if isinstance(item, dict)
                        and item.get("status") == "granted"
                        and item.get("permission")
                    ]
                    if parsed:
                        return list(dict.fromkeys(parsed))
            except httpx.RequestError:
                return None

            app_id = self._app_id()
            app_secret = self._app_secret()
            if app_id and app_secret:
                try:
                    dbg_resp = await c.get(
                        self._graph_url("debug_token"),
                        params={
                            "input_token": access_token,
                            "access_token": f"{app_id}|{app_secret}",
                        },
                    )
                    if dbg_resp.status_code == 200:
                        dbg_data = (dbg_resp.json() or {}).get("data") or {}
                        if dbg_data.get("is_valid") is False:
                            return None
                        raw_scopes = dbg_data.get("scopes") or []
                        parsed_dbg = [str(s).strip() for s in raw_scopes if str(s).strip()]
                        if parsed_dbg:
                            return list(dict.fromkeys(parsed_dbg))
                except httpx.RequestError:
                    return None
            return None

        if client is not None:
            return await _query(client)
        async with httpx.AsyncClient(timeout=10.0) as own_client:
            return await _query(own_client)

    async def exchange_authorization_code(
        self,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str | None = None,
    ) -> OAuthTokenBundle:
        self.ensure_configured()
        fallback_scopes = [
            "instagram_basic",
            "instagram_content_publish",
            "instagram_manage_comments",
        ]
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                self._graph_url("oauth/access_token"),
                params={
                    "client_id": self._app_id(),
                    "client_secret": self._app_secret(),
                    "redirect_uri": redirect_uri,
                    "code": code,
                },
            )
            if resp.status_code >= 400:
                graph_code, subcode, mapped_code, err_msg = parse_meta_graph_error(resp)
                detail_msg = (
                    f"[Meta {graph_code}/{subcode}] {err_msg}"
                    if graph_code is not None and subcode is not None
                    else err_msg
                )
                raise ExternalProviderException(
                    message=f"Instagram Unified Login token exchange failed: {detail_msg}",
                    code=mapped_code,
                    status_code=401 if graph_code in (100, 190) else 502,
                    details={"status": resp.status_code, "graph_code": graph_code},
                )
            data = resp.json()
            access_token = data.get("access_token")
            if not access_token:
                raise ExternalProviderException(
                    message="Instagram Unified Login token response omitted access_token.",
                    status_code=502,
                )
            raw_exp = data.get("expires_in")

            # Exchange only if Meta returned a short-lived user token rather than a Unified Login SUAT
            if raw_exp is not None and 0 < int(raw_exp) < 86400:
                long_resp = await client.get(
                    self._graph_url("oauth/access_token"),
                    params={
                        "grant_type": "fb_exchange_token",
                        "client_id": self._app_id(),
                        "client_secret": self._app_secret(),
                        "fb_exchange_token": access_token,
                    },
                )
                if long_resp.status_code < 400:
                    long_data = long_resp.json()
                    access_token = long_data.get("access_token") or access_token
                    if "expires_in" in long_data:
                        raw_exp = long_data.get("expires_in")

            expires_at = (
                utc_now() + timedelta(seconds=int(raw_exp))
                if raw_exp is not None and int(raw_exp) > 0
                else None
            )

            live_scopes = await self.fetch_granted_scopes(str(access_token), client=client)
            granted_scopes = live_scopes if live_scopes else fallback_scopes

        return OAuthTokenBundle(
            access_token=str(access_token),
            expires_at=expires_at,
            scopes=granted_scopes,
        )

    async def fetch_account_profile(self, access_token: str) -> SocialProfileCandidate:
        accounts = await self.fetch_available_accounts(access_token)
        if not accounts:
            raise ExternalProviderException(
                message=(
                    "No Instagram Professional (Business or Creator) account was assigned via Meta Unified Login. "
                    "Ensure the Instagram account is switched to Business/Creator and assigned to your Business Portfolio."
                )
            )
        return accounts[0]

    async def fetch_available_accounts(self, access_token: str) -> list[SocialProfileCandidate]:
        accounts_data: list[dict[str, Any]] = []
        next_url: str | None = self._graph_url("me/assigned_instagram_accounts")
        next_params: dict[str, Any] | None = {
            "fields": "id,username,name,profile_picture_url,account_type",
            "limit": 100,
            "access_token": access_token,
        }

        async with httpx.AsyncClient(timeout=15.0) as client:
            for page_idx in range(5):
                if not next_url:
                    break
                resp = await client.get(next_url, params=next_params)
                if page_idx == 0 and resp.status_code == 400:
                    graph_code, _, _, _ = parse_meta_graph_error(resp)
                    if graph_code == 100:
                        resp = await client.get(
                            self._graph_url("me/assigned_instagram_accounts"),
                            params={
                                "fields": "id,username",
                                "limit": 100,
                                "access_token": access_token,
                            },
                        )

                if resp.status_code >= 400:
                    graph_code, _, mapped_code, err_msg = parse_meta_graph_error(resp)
                    raise ExternalProviderException(
                        message=f"Failed to query assigned Instagram accounts: {err_msg}",
                        code=mapped_code,
                        status_code=401 if graph_code == 190 else 502,
                        details={"status": resp.status_code, "graph_code": graph_code},
                    )
                payload = resp.json()
                accounts_data.extend(payload.get("data", []))
                next_url = payload.get("paging", {}).get("next")
                next_params = None

        candidates: list[SocialProfileCandidate] = []
        seen_ids: set[str] = set()
        for ig in accounts_data:
            ig_id = str(ig["id"])
            if ig_id in seen_ids:
                continue
            seen_ids.add(ig_id)
            username = str(ig.get("username") or ig_id)
            display_name = str(ig.get("name") or username)
            raw_acct_type = str(ig.get("account_type") or "").upper()
            acct_type = (
                AccountType.INSTAGRAM_CREATOR
                if "CREATOR" in raw_acct_type
                else AccountType.INSTAGRAM_BUSINESS
            )
            candidates.append(
                SocialProfileCandidate(
                    platform_account_id=ig_id,
                    account_type=acct_type,
                    username=username,
                    display_name=display_name,
                    profile_image_url=ig.get("profile_picture_url"),
                    metadata={"auth_method": "unified_login"},
                )
            )
        return candidates

    async def refresh_access_token(self, refresh_token: str) -> OAuthTokenBundle:
        self.ensure_configured()
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                self._graph_url("oauth/access_token"),
                params={
                    "grant_type": "fb_exchange_token",
                    "client_id": self._app_id(),
                    "client_secret": self._app_secret(),
                    "fb_exchange_token": refresh_token,
                },
            )
        if resp.status_code >= 400:
            _, _, mapped_code, err_msg = parse_meta_graph_error(resp)
            raise ExternalProviderException(
                message=f"Instagram token exchange refresh failed: {err_msg}",
                code=mapped_code,
                status_code=401,
            )
        data = resp.json()
        new_tok = data.get("access_token")
        if not new_tok:
            raise UnsupportedFeatureException(
                message="Instagram did not return a refreshed token; please reconnect."
            )
        raw_exp = data.get("expires_in")
        expires_at = (
            utc_now() + timedelta(seconds=int(raw_exp))
            if raw_exp is not None and int(raw_exp) > 0
            else None
        )
        return OAuthTokenBundle(access_token=str(new_tok), expires_at=expires_at)

    def refresh_access_token_sync(self, refresh_token: str) -> OAuthTokenBundle:
        self.ensure_configured()
        with httpx.Client(timeout=15.0) as client:
            resp = client.get(
                self._graph_url("oauth/access_token"),
                params={
                    "grant_type": "fb_exchange_token",
                    "client_id": self._app_id(),
                    "client_secret": self._app_secret(),
                    "fb_exchange_token": refresh_token,
                },
            )
        if resp.status_code >= 400:
            _, _, mapped_code, err_msg = parse_meta_graph_error(resp)
            raise ExternalProviderException(
                message=f"Instagram token exchange refresh failed: {err_msg}",
                code=mapped_code,
                status_code=401,
            )
        data = resp.json()
        new_tok = data.get("access_token")
        if not new_tok:
            raise UnsupportedFeatureException(
                message="Instagram did not return a refreshed token; please reconnect."
            )
        raw_exp = data.get("expires_in")
        expires_at = (
            utc_now() + timedelta(seconds=int(raw_exp))
            if raw_exp is not None and int(raw_exp) > 0
            else None
        )
        return OAuthTokenBundle(access_token=str(new_tok), expires_at=expires_at)

    def validate_post(
        self,
        *,
        variant: dict[str, Any],
        media_items: list[dict[str, Any]],
        account: dict[str, Any],
    ) -> tuple[list[str], list[str]]:
        errors: list[str] = []
        warnings: list[str] = []
        caps = self.capabilities

        if account.get("status") not in (None, "connected"):
            errors.append(
                f"Instagram account '@{account.get('username', '')}' is in status '{account.get('status')}'. Reconnect before publishing."
            )

        account_type = account.get("account_type")
        if account_type and account_type not in [t.value for t in caps.supported_account_types]:
            errors.append(
                f"Account type '{account_type}' is not supported for Instagram API publishing; use a Business or Creator account."
            )

        scopes = {str(s) for s in (account.get("scopes") or []) if s}
        if scopes and not scopes.intersection(
            {"instagram_content_publish", "instagram_business_content_publish"}
        ):
            errors.append(
                "Connected Instagram account lacks `instagram_content_publish` permission. Reconnect with publishing permissions."
            )

        post_format = str(variant.get("post_format") or "post").lower().strip()
        if post_format not in ("post", "reel", "story"):
            errors.append(f"Unsupported Instagram format '{post_format}'. Choose post, reel, or story.")
            post_format = "post"

        caption = (variant.get("caption") or "").strip()
        hashtags = variant.get("hashtags") or []
        combined_caption = _compose_caption_with_hashtags(caption, hashtags)
        first_comment = (variant.get("first_comment") or "").strip()
        location_text = (variant.get("location") or "").strip()
        location_id = (variant.get("location_id") or "").strip()
        collaborators = [str(c).strip().lstrip("@").lower() for c in (variant.get("collaborators") or []) if str(c).strip()]
        disable_comments = bool(variant.get("disable_comments", False))
        hide_like_counts = bool(variant.get("hide_like_and_view_counts", False))
        thumb_offset_ms = variant.get("thumb_offset_ms")
        cover_media_id = variant.get("cover_media_id")
        alt_text = (variant.get("alt_text") or "").strip()
        media_alt_texts = variant.get("media_alt_texts") or {}

        if len(hashtags) > caps.max_hashtags:
            errors.append(f"Too many hashtags ({len(hashtags)}/{caps.max_hashtags} max).")

        if hide_like_counts:
            warnings.append(
                "Hiding like and view counts is not exposed by Meta Instagram Graph API v22.0; update it inside the Instagram app after publishing."
            )

        if post_format == "story":
            if combined_caption or first_comment or location_text or location_id:
                warnings.append(
                    "Instagram Stories Graph API does not attach feed captions, first comments, or location tags; only the image or video will publish to your Story."
                )
            if collaborators:
                errors.append("Instagram Stories Graph API does not support collaborator invitations.")
            if disable_comments:
                warnings.append("Turn off commenting applies to Feed Posts and Reels only, not Stories.")
            if account_type == AccountType.INSTAGRAM_CREATOR.value:
                warnings.append(
                    "Instagram Stories API publishing is intended for Business accounts; Creator accounts may be restricted by Meta."
                )
        else:
            if len(combined_caption) > IG_CAPTION_MAX_CHARS:
                errors.append(
                    f"Instagram caption plus hashtags exceeds {IG_CAPTION_MAX_CHARS} characters ({len(combined_caption)}/{IG_CAPTION_MAX_CHARS})."
                )
            if len(collaborators) > 3:
                errors.append("Instagram allows at most 3 collaborators per post or reel.")
            if first_comment:
                if len(first_comment) > IG_CAPTION_MAX_CHARS:
                    errors.append(
                        f"First comment exceeds Instagram limit ({len(first_comment)}/{IG_CAPTION_MAX_CHARS} characters)."
                    )
                if scopes and not scopes.intersection(
                    {"instagram_manage_comments", "instagram_business_manage_comments"}
                ):
                    errors.append(
                        "First comment requires `instagram_manage_comments` permission on this connected account."
                    )
            if disable_comments and scopes and not scopes.intersection(
                {"instagram_manage_comments", "instagram_business_manage_comments"}
            ):
                errors.append(
                    "Turn off commenting requires `instagram_manage_comments` permission on this connected account."
                )
            if location_id and not location_id.isdigit():
                errors.append("Instagram location_id must be a numeric Facebook Place Page ID.")
            elif location_text and not location_id:
                warnings.append(
                    "Location name appears in preview only; Meta API geotagging requires a numeric Facebook Place location_id."
                )
            if post_format != "reel" and (thumb_offset_ms is not None or cover_media_id):
                warnings.append("Reel cover settings only apply when publishing as an Instagram Reel.")

        if alt_text or media_alt_texts:
            if post_format != "post":
                warnings.append("Accessibility alt text is supported on Feed images and carousel images only (not Reels or Stories).")
            elif alt_text and len(alt_text) > 1000:
                errors.append("Alt text exceeds Instagram's 1000-character limit.")
            for val in media_alt_texts.values():
                if len(str(val)) > 1000:
                    errors.append("Carousel image alt text exceeds Instagram's 1000-character limit.")

        if not media_items:
            errors.append("Instagram requires at least one image or video and does not support text-only posts.")
            return errors, warnings

        for item in media_items:
            if item.get("status") != "ready":
                errors.append(
                    f"Media '{item.get('filename', item.get('_id'))}' is not ready for publishing."
                )
            mtype = item.get("media_type")
            mime = (item.get("mime_type") or "").lower().strip()
            size_bytes = item.get("processed_size_bytes") or item.get("file_size_bytes")
            width = item.get("width")
            height = item.get("height")
            duration = item.get("duration_seconds")

            if mtype == MediaType.IMAGE:
                if mime and mime not in IG_ALLOWED_IMAGE_MIMES:
                    if mime in ("image/png", "image/webp", "image/gif"):
                        if not item.get("processed_key"):
                            warnings.append(
                                f"Instagram Graph API requires JPEG images (uploaded '{mime}'); convert or upload a .jpg/.jpeg image."
                            )
                    else:
                        errors.append(
                            f"Instagram Graph API does not support '{mime}' images; upload a JPEG, PNG, or WEBP image."
                        )
                if isinstance(size_bytes, (int, float)) and size_bytes > IG_IMAGE_MAX_BYTES:
                    errors.append(
                        f"Image '{item.get('filename', '')}' exceeds Instagram's 8 MB image limit."
                    )
                if post_format == "post" and isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
                    if width < 320:
                        errors.append(
                            f"Image width ({width}px) is below Instagram's 320px minimum width."
                        )
                    ratio = width / height
                    if ratio < IG_MIN_ASPECT_RATIO - 0.02 or ratio > IG_MAX_ASPECT_RATIO + 0.02:
                        warnings.append(
                            f"Image aspect ratio ({width}x{height}) is outside Instagram's recommended 4:5 to 1.91:1 range and may be cropped or rejected by Meta."
                        )
            elif mtype == MediaType.VIDEO:
                if mime and mime not in IG_ALLOWED_VIDEO_MIMES:
                    errors.append(
                        f"Instagram requires MP4 or MOV video containers (uploaded '{mime}'); WebM is not accepted by Meta Graph API."
                    )
                if post_format == "reel" and isinstance(duration, (int, float)):
                    if duration < IG_REEL_MIN_DURATION_SECONDS or duration > IG_REEL_MAX_DURATION_SECONDS:
                        errors.append(
                            f"Instagram Reels must be between 3 seconds and 15 minutes (uploaded video is {duration:.1f}s)."
                        )
                    if thumb_offset_ms is not None and thumb_offset_ms > int(duration * 1000):
                        errors.append("Selected Reel cover offset exceeds the video duration.")
                    if isinstance(width, int) and isinstance(height, int) and width > height:
                        warnings.append(
                            "Reels perform best in vertical 9:16 portrait orientation (this video is landscape)."
                        )
                elif post_format == "story" and isinstance(duration, (int, float)):
                    if duration > IG_STORY_MAX_DURATION_SECONDS:
                        errors.append(
                            f"Instagram Story videos must be 60 seconds or less (uploaded video is {duration:.1f}s)."
                        )
                elif post_format == "post" and isinstance(duration, (int, float)) and len(media_items) > 1:
                    if duration < 3.0 or duration > 60.0:
                        errors.append(
                            f"Instagram Carousel videos must be between 3 and 60 seconds (uploaded video is {duration:.1f}s)."
                        )

        if post_format == "reel":
            if len(media_items) != 1 or media_items[0].get("media_type") != MediaType.VIDEO:
                errors.append(
                    "Instagram Reels require exactly 1 video file (MP4/MOV); images cannot be published as a Reel."
                )
        elif post_format == "story":
            if len(media_items) != 1:
                errors.append(
                    "Instagram Stories support exactly 1 image or 1 video per Story; carousels are not supported."
                )
        else:
            if len(media_items) > caps.max_images:
                errors.append(f"Instagram allows at most {caps.max_images} items in a carousel.")
            elif len(media_items) == 1 and media_items[0].get("media_type") == MediaType.VIDEO:
                errors.append(
                    "Instagram Feed Posts in Graph API v22.0 do not support standalone videos; switch format to Reel or Story, or attach 2+ media items as a Carousel."
                )

        return errors, warnings

    async def validate_connection(
        self, access_token: str, account: dict[str, Any]
    ) -> tuple[bool, str | None]:
        ig_id = account["platform_account_id"]
        auth_method = (account.get("metadata") or {}).get("auth_method")
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                self._graph_url(str(ig_id), auth_method=auth_method),
                params={"fields": "id,username", "access_token": access_token},
            )
        if resp.status_code == 200:
            return True, None
        _, _, _, err_msg = parse_meta_graph_error(resp)
        return False, f"Instagram Graph API ({resp.status_code}): {err_msg}"

    def _poll_container_state(
        self,
        client: httpx.Client,
        creation_id: str,
        access_token: str,
        *,
        max_polls: int = 4,
        interval_seconds: float = 1.5,
    ) -> tuple[str, str | None]:
        """Poll Meta container state briefly; return ('FINISHED'|'IN_PROGRESS'|'ERROR', detail)."""
        for poll_idx in range(max_polls):
            status_resp = client.get(
                self._graph_url(creation_id),
                params={"fields": "status_code,status", "access_token": access_token},
            )
            if status_resp.status_code >= 400:
                _, _, _, err_msg = parse_meta_graph_error(status_resp)
                return "ERROR", f"Failed to poll Instagram media container: {err_msg}"
            payload = status_resp.json()
            status_code = str(payload.get("status_code") or "").upper()
            if status_code in ("FINISHED", "PUBLISHED"):
                return "FINISHED", None
            if status_code in ("ERROR", "EXPIRED"):
                detail = payload.get("status")
                msg = f"Instagram media container failed with status {status_code}"
                if detail:
                    msg = f"{msg}: {detail}"
                return "ERROR", msg
            if poll_idx + 1 < max_polls:
                time.sleep(interval_seconds)
        return "IN_PROGRESS", "Instagram is still processing your media container."

    def _poll_container_ready(
        self,
        client: httpx.Client,
        creation_id: str,
        access_token: str,
        *,
        max_polls: int = 45,
        interval_seconds: float = 2.0,
    ) -> tuple[bool, str | None]:
        state, msg = self._poll_container_state(
            client,
            creation_id,
            access_token,
            max_polls=max_polls,
            interval_seconds=interval_seconds,
        )
        if state == "FINISHED":
            return True, None
        if state == "IN_PROGRESS":
            return False, "Instagram media container processing timed out while waiting for FINISHED."
        return False, msg

    def _fetch_permalink(
        self, client: httpx.Client, media_id: str, access_token: str
    ) -> str | None:
        try:
            resp = client.get(
                self._graph_url(media_id),
                params={"fields": "id,permalink", "access_token": access_token},
                timeout=8.0,
            )
            if resp.status_code == 200:
                p_json = resp.json()
                permalink_val = p_json.get("permalink") if isinstance(p_json, dict) else None
                return permalink_val if isinstance(permalink_val, str) else None
        except Exception as exc:
            logger.warning("instagram_permalink_fetch_failed", media_id=media_id, error=str(exc))
        return None

    def _publish_first_comment(
        self,
        client: httpx.Client,
        *,
        media_id: str,
        message: str,
        access_token: str,
    ) -> dict[str, Any]:
        try:
            resp = client.post(
                self._graph_url(f"{media_id}/comments"),
                data={"message": message, "access_token": access_token},
                timeout=15.0,
            )
            if resp.status_code >= 400:
                _, _, _, err_msg = parse_meta_graph_error(resp)
                return {
                    "first_comment_status": "failed",
                    "first_comment_id": None,
                    "first_comment_error": err_msg,
                }
            return {
                "first_comment_status": "published",
                "first_comment_id": str(resp.json().get("id") or ""),
                "first_comment_error": None,
            }
        except httpx.RequestError as exc:
            return {
                "first_comment_status": "failed",
                "first_comment_id": None,
                "first_comment_error": f"Network error posting first comment: {exc}",
            }

    def _apply_comment_enabled(
        self,
        client: httpx.Client,
        *,
        media_id: str,
        comment_enabled: bool,
        access_token: str,
    ) -> dict[str, Any]:
        try:
            resp = client.post(
                self._graph_url(media_id),
                data={
                    "comment_enabled": "true" if comment_enabled else "false",
                    "access_token": access_token,
                },
                timeout=15.0,
            )
            if resp.status_code >= 400:
                _, _, _, err_msg = parse_meta_graph_error(resp)
                return {
                    "comment_control_status": "failed",
                    "comment_control_error": err_msg,
                }
            return {
                "comment_control_status": "applied",
                "comment_control_error": None,
            }
        except httpx.RequestError as exc:
            return {
                "comment_control_status": "failed",
                "comment_control_error": f"Network error updating comment settings: {exc}",
            }

    def publish_post_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        snapshot: dict[str, Any],
        uploaded_media: list[dict[str, Any]],
    ) -> PublishOutcome:
        ig_id = account["platform_account_id"]
        post_format = str(snapshot.get("post_format") or "post").lower().strip()
        caption = _compose_caption_with_hashtags(
            snapshot.get("caption") or "", snapshot.get("hashtags")
        )
        location_id = (snapshot.get("location_id") or "").strip() or None
        share_to_feed = snapshot.get("share_to_feed")
        first_comment = (snapshot.get("first_comment") or "").strip()
        collaborators = [
            str(c).strip().lstrip("@").lower()
            for c in (snapshot.get("collaborators") or [])
            if str(c).strip()
        ][:3]
        is_ai_generated = bool(snapshot.get("is_ai_generated", False))
        disable_comments = bool(snapshot.get("disable_comments", False))
        thumb_offset_ms = snapshot.get("thumb_offset_ms")
        cover_url = snapshot.get("cover_url")
        media_alt_texts = snapshot.get("media_alt_texts") or {}

        if not uploaded_media:
            return PublishOutcome(
                success=False,
                error_code="UNSUPPORTED_OPERATION",
                error_message="Instagram requires at least one image or video.",
                manual_share_data=self.build_manual_share_data(
                    snapshot=snapshot,
                    reason="Instagram API does not support text-only posts.",
                ),
            )

        if post_format == "post" and len(uploaded_media) == 1 and uploaded_media[0].get("media_type") == MediaType.VIDEO:
            return PublishOutcome(
                success=False,
                retryable=False,
                error_code="INSTAGRAM_UNSUPPORTED_FEED_VIDEO",
                error_message=(
                    "Instagram Feed Posts in Graph API v22.0 do not support standalone videos; "
                    "publish this video as a Reel or Story instead."
                ),
            )

        if post_format == "reel" and (len(uploaded_media) != 1 or uploaded_media[0].get("media_type") != MediaType.VIDEO):
            return PublishOutcome(
                success=False,
                retryable=False,
                error_code="INSTAGRAM_REEL_VIDEO_REQUIRED",
                error_message="Instagram Reels require exactly one video file.",
            )

        if post_format == "story" and len(uploaded_media) != 1:
            return PublishOutcome(
                success=False,
                retryable=False,
                error_code="INSTAGRAM_STORY_SINGLE_MEDIA_ONLY",
                error_message="Instagram Stories support exactly one image or video.",
            )

        creation_id: str | None = None
        try:
            with httpx.Client(timeout=45.0) as client:
                if post_format == "story":
                    item = uploaded_media[0]
                    media_url = str(item.get("download_url") or "")
                    if not self.is_public_media_url(media_url):
                        return build_public_media_url_failure("Instagram")
                    params: dict[str, Any] = {
                        "media_type": "STORIES",
                        "access_token": access_token,
                    }
                    if is_ai_generated:
                        params["is_ai_generated"] = "true"
                    if item.get("media_type") == MediaType.VIDEO:
                        params["video_url"] = media_url
                    else:
                        params["image_url"] = media_url
                    c_resp = client.post(self._graph_url(f"{ig_id}/media"), data=params)
                    if c_resp.status_code >= 400:
                        return build_meta_failure_outcome(
                            resp=c_resp,
                            platform_prefix="INSTAGRAM",
                            retry_after_seconds=self._extract_retry_after(c_resp),
                        )
                    creation_id = str(c_resp.json()["id"])
                    state, err = self._poll_container_state(
                        client,
                        creation_id,
                        access_token,
                        max_polls=4 if item.get("media_type") == MediaType.VIDEO else 4,
                    )
                    if state == "IN_PROGRESS":
                        return PublishOutcome(
                            success=True,
                            processing_pending=True,
                            creation_id=creation_id,
                            provider_processing_status="IN_PROGRESS",
                            upload_progress_pct=100,
                            status_message="Media uploaded to Instagram. Instagram is processing your story...",
                            extra={"post_format": post_format},
                        )
                    if state != "FINISHED":
                        return PublishOutcome(
                            success=False,
                            retryable=True,
                            creation_id=creation_id,
                            error_code="INSTAGRAM_STORY_PROCESSING_FAILED",
                            error_message=err,
                        )
                elif post_format == "reel" or (len(uploaded_media) == 1 and uploaded_media[0].get("media_type") == MediaType.VIDEO):
                    item = uploaded_media[0]
                    media_url = str(item.get("download_url") or "")
                    if not self.is_public_media_url(media_url):
                        return build_public_media_url_failure("Instagram")
                    params = {
                        "media_type": "REELS",
                        "video_url": media_url,
                        "caption": caption,
                        "access_token": access_token,
                    }
                    if share_to_feed is not None:
                        params["share_to_feed"] = "true" if share_to_feed else "false"
                    if cover_url and self.is_public_media_url(str(cover_url)):
                        params["cover_url"] = str(cover_url)
                    elif isinstance(thumb_offset_ms, int) and thumb_offset_ms >= 0:
                        params["thumb_offset"] = str(thumb_offset_ms)
                    if location_id and location_id.isdigit():
                        params["location_id"] = location_id
                    if collaborators:
                        params["collaborators"] = json.dumps(collaborators)
                    if is_ai_generated:
                        params["is_ai_generated"] = "true"

                    c_resp = client.post(self._graph_url(f"{ig_id}/media"), data=params)
                    if c_resp.status_code >= 400:
                        return build_meta_failure_outcome(
                            resp=c_resp,
                            platform_prefix="INSTAGRAM",
                            retry_after_seconds=self._extract_retry_after(c_resp),
                        )
                    creation_id = str(c_resp.json()["id"])
                    ready, err = self._poll_container_ready(
                        client, creation_id, access_token, max_polls=4
                    )
                    if (
                        not ready
                        and err
                        == "Instagram media container processing timed out while waiting for FINISHED."
                    ):
                        return PublishOutcome(
                            success=True,
                            processing_pending=True,
                            creation_id=creation_id,
                            provider_processing_status="IN_PROGRESS",
                            upload_progress_pct=100,
                            status_message="Media uploaded to Instagram. Instagram is processing your video container...",
                            extra={"post_format": post_format},
                        )
                    if not ready:
                        return PublishOutcome(
                            success=False,
                            retryable=True,
                            creation_id=creation_id,
                            error_code="INSTAGRAM_VIDEO_PROCESSING_FAILED",
                            error_message=err,
                        )
                elif len(uploaded_media) == 1:
                    item = uploaded_media[0]
                    media_url = str(item.get("download_url") or "")
                    if not self.is_public_media_url(media_url):
                        return build_public_media_url_failure("Instagram")
                    params = {
                        "image_url": media_url,
                        "caption": caption,
                        "access_token": access_token,
                    }
                    item_id = str(item.get("id") or "")
                    item_alt = str(media_alt_texts.get(item_id) or snapshot.get("alt_text") or "").strip()
                    if item_alt:
                        params["alt_text"] = item_alt[:1000]
                    if location_id and location_id.isdigit():
                        params["location_id"] = location_id
                    if collaborators:
                        params["collaborators"] = json.dumps(collaborators)
                    if is_ai_generated:
                        params["is_ai_generated"] = "true"

                    c_resp = client.post(self._graph_url(f"{ig_id}/media"), data=params)
                    if c_resp.status_code >= 400:
                        return build_meta_failure_outcome(
                            resp=c_resp,
                            platform_prefix="INSTAGRAM",
                            retry_after_seconds=self._extract_retry_after(c_resp),
                        )
                    creation_id = str(c_resp.json()["id"])
                else:
                    child_ids: list[str] = []
                    has_video = False
                    child_alt_text = snapshot.get("alt_text")
                    for item in uploaded_media[:10]:
                        media_url = str(item.get("download_url") or "")
                        if not self.is_public_media_url(media_url):
                            return build_public_media_url_failure("Instagram")
                        child_params: dict[str, Any] = {
                            "is_carousel_item": "true",
                            "access_token": access_token,
                        }
                        is_video = item.get("media_type") == MediaType.VIDEO
                        if is_video:
                            has_video = True
                            child_params["media_type"] = "VIDEO"
                            child_params["video_url"] = media_url
                        else:
                            child_params["image_url"] = media_url
                            item_id = str(item.get("id") or "")
                            item_alt = str(media_alt_texts.get(item_id) or child_alt_text or "").strip()
                            if item_alt:
                                child_params["alt_text"] = item_alt[:1000]
                        ch_resp = client.post(self._graph_url(f"{ig_id}/media"), data=child_params)
                        if ch_resp.status_code >= 400:
                            return build_meta_failure_outcome(
                                resp=ch_resp,
                                platform_prefix="INSTAGRAM",
                                retry_after_seconds=self._extract_retry_after(ch_resp),
                            )
                        child_id = str(ch_resp.json()["id"])
                        if is_video:
                            ready, err = self._poll_container_ready(
                                client, child_id, access_token, max_polls=45
                            )
                            if not ready:
                                return PublishOutcome(
                                    success=False,
                                    retryable=True,
                                    error_code="INSTAGRAM_CAROUSEL_VIDEO_PROCESSING_FAILED",
                                    error_message=err,
                                )
                        child_ids.append(child_id)

                    car_data: dict[str, Any] = {
                        "media_type": "CAROUSEL",
                        "children": ",".join(child_ids),
                        "caption": caption,
                        "access_token": access_token,
                    }
                    if location_id and location_id.isdigit():
                        car_data["location_id"] = location_id
                    if collaborators:
                        car_data["collaborators"] = json.dumps(collaborators)
                    if is_ai_generated:
                        car_data["is_ai_generated"] = "true"

                    car_resp = client.post(self._graph_url(f"{ig_id}/media"), data=car_data)
                    if car_resp.status_code >= 400:
                        return build_meta_failure_outcome(
                            resp=car_resp,
                            platform_prefix="INSTAGRAM",
                            retry_after_seconds=self._extract_retry_after(car_resp),
                        )
                    creation_id = str(car_resp.json()["id"])
                    if has_video:
                        ready, err = self._poll_container_ready(
                            client, creation_id, access_token, max_polls=4
                        )
                        if (
                            not ready
                            and err
                            == "Instagram media container processing timed out while waiting for FINISHED."
                        ):
                            return PublishOutcome(
                                success=True,
                                processing_pending=True,
                                creation_id=creation_id,
                                provider_processing_status="IN_PROGRESS",
                                upload_progress_pct=100,
                                status_message="Carousel uploaded to Instagram. Instagram is processing your video carousel...",
                                extra={"post_format": post_format},
                            )
                        if not ready:
                            return PublishOutcome(
                                success=False,
                                retryable=True,
                                creation_id=creation_id,
                                error_code="INSTAGRAM_CAROUSEL_PROCESSING_FAILED",
                                error_message=err,
                            )

                # Only media_publish mutation can leave an ambiguous published state on timeout
                try:
                    pub_resp = client.post(
                        self._graph_url(f"{ig_id}/media_publish"),
                        data={"creation_id": creation_id, "access_token": access_token},
                    )
                except (httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
                    return PublishOutcome(
                        success=False,
                        ambiguous=True,
                        creation_id=creation_id,
                        error_code="PROVIDER_RESPONSE_LOST",
                        error_message=f"Instagram publish timed out after container creation: {exc}",
                    )
        except httpx.RequestError as exc:
            return PublishOutcome(
                success=False,
                retryable=True,
                creation_id=creation_id,
                error_code="NETWORK_ERROR",
                error_message=f"Network error contacting Instagram: {exc}",
            )

        if pub_resp.status_code >= 400:
            return build_meta_failure_outcome(
                resp=pub_resp,
                platform_prefix="INSTAGRAM",
                retry_after_seconds=self._extract_retry_after(pub_resp),
            )

        media_id = str(pub_resp.json()["id"])
        return self._finalize_published_container(
            media_id=media_id,
            creation_id=creation_id,
            post_format=post_format,
            first_comment=first_comment,
            disable_comments=disable_comments,
            access_token=access_token,
            http_status=pub_resp.status_code,
            trace_id=pub_resp.headers.get("x-fb-trace-id"),
        )

    def _finalize_published_container(
        self,
        *,
        media_id: str,
        creation_id: str | None,
        post_format: str,
        first_comment: str,
        disable_comments: bool,
        access_token: str,
        http_status: int | None = 200,
        trace_id: str | None = None,
    ) -> PublishOutcome:
        extra: dict[str, Any] = {"post_format": post_format}
        permalink: str | None = None
        with httpx.Client(timeout=15.0) as client:
            if post_format != "story":
                permalink = self._fetch_permalink(client, media_id, access_token)
            if first_comment and post_format in ("post", "reel"):
                extra.update(
                    self._publish_first_comment(
                        client,
                        media_id=media_id,
                        message=first_comment,
                        access_token=access_token,
                    )
                )
            if disable_comments and post_format in ("post", "reel"):
                extra.update(
                    self._apply_comment_enabled(
                        client,
                        media_id=media_id,
                        comment_enabled=False,
                        access_token=access_token,
                    )
                )

        return PublishOutcome(
            success=True,
            processing_pending=False,
            external_post_id=media_id,
            external_post_url=permalink,
            creation_id=creation_id,
            provider_processing_status="FINISHED",
            upload_progress_pct=100,
            status_message="Published successfully on Instagram.",
            http_status=http_status,
            provider_request_id=trace_id,
            extra=extra,
        )

    def verify_publish_status_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        snapshot: dict[str, Any],
        external_post_id: str | None,
        creation_id: str | None = None,
    ) -> PublishOutcome:
        """Complete media_publish once an Instagram container finishes processing, or verify published media."""
        if external_post_id:
            status_info = self.fetch_post_status_sync(
                access_token=access_token,
                account=account,
                external_post_id=str(external_post_id),
            )
            if status_info.get("exists") is True:
                return PublishOutcome(
                    success=True,
                    processing_pending=False,
                    external_post_id=external_post_id,
                    external_post_url=status_info.get("permalink"),
                    creation_id=creation_id,
                    provider_processing_status="FINISHED",
                    upload_progress_pct=100,
                    status_message="Published successfully on Instagram.",
                )
            return PublishOutcome(
                success=False,
                external_post_id=external_post_id,
                error_code="INSTAGRAM_POST_NOT_FOUND",
                error_message=status_info.get("reason") or "Instagram media could not be verified.",
            )

        if not creation_id:
            return PublishOutcome(
                success=False,
                error_code="INSTAGRAM_MISSING_CONTAINER_ID",
                error_message="Instagram container ID is missing.",
            )

        ig_id = account["platform_account_id"]
        post_format = str((snapshot or {}).get("post_format") or "post").lower().strip()
        first_comment = str((snapshot or {}).get("first_comment") or "").strip()
        disable_comments = bool((snapshot or {}).get("disable_comments", False))

        try:
            with httpx.Client(timeout=30.0) as client:
                state_resp = client.get(
                    self._graph_url(str(creation_id)),
                    params={"fields": "status_code,status", "access_token": access_token},
                )
                if state_resp.status_code == 429 or state_resp.status_code >= 500:
                    return PublishOutcome(
                        success=True,
                        processing_pending=True,
                        retryable=True,
                        creation_id=creation_id,
                        provider_processing_status="IN_PROGRESS",
                        upload_progress_pct=100,
                        status_message="Instagram is processing your media container...",
                    )
                if state_resp.status_code >= 400:
                    _, _, mapped_code, err_msg = parse_meta_graph_error(state_resp)
                    return PublishOutcome(
                        success=False,
                        creation_id=creation_id,
                        error_code=mapped_code,
                        error_message=err_msg,
                    )
                st_payload = state_resp.json()
                status_code = str(st_payload.get("status_code") or "").upper()
                if status_code in ("ERROR", "EXPIRED"):
                    detail = st_payload.get("status")
                    return PublishOutcome(
                        success=False,
                        creation_id=creation_id,
                        provider_processing_status=status_code,
                        error_code="INSTAGRAM_CONTAINER_FAILED",
                        error_message=f"Instagram container {status_code}: {detail or 'processing failed'}.",
                    )
                if status_code not in ("FINISHED", "PUBLISHED"):
                    return PublishOutcome(
                        success=True,
                        processing_pending=True,
                        creation_id=creation_id,
                        provider_processing_status=status_code or "IN_PROGRESS",
                        upload_progress_pct=100,
                        status_message="Instagram is still processing your media container...",
                    )

                pub_resp = client.post(
                    self._graph_url(f"{ig_id}/media_publish"),
                    data={"creation_id": str(creation_id), "access_token": access_token},
                )
        except (httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
            return PublishOutcome(
                success=False,
                ambiguous=True,
                creation_id=creation_id,
                error_code="PROVIDER_RESPONSE_LOST",
                error_message=f"Instagram publish timed out after container finished: {exc}",
            )
        except httpx.RequestError:
            return PublishOutcome(
                success=True,
                processing_pending=True,
                retryable=True,
                creation_id=creation_id,
                provider_processing_status="IN_PROGRESS",
                upload_progress_pct=100,
                status_message="Waiting to finalize Instagram publication...",
            )

        if pub_resp.status_code >= 400:
            return build_meta_failure_outcome(
                resp=pub_resp,
                platform_prefix="INSTAGRAM",
                retry_after_seconds=self._extract_retry_after(pub_resp),
            )
        media_id = str(pub_resp.json()["id"])
        return self._finalize_published_container(
            media_id=media_id,
            creation_id=str(creation_id),
            post_format=post_format,
            first_comment=first_comment,
            disable_comments=disable_comments,
            access_token=access_token,
            http_status=pub_resp.status_code,
            trace_id=pub_resp.headers.get("x-fb-trace-id"),
        )

    def fetch_post_status_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
    ) -> dict[str, Any]:
        auth_method = str((account.get("metadata") or {}).get("auth_method") or "unified_login")
        ig_user_id = str(account.get("platform_account_id") or "me")
        try:
            with httpx.Client(timeout=12.0) as client:
                resp = client.get(
                    self._graph_url(external_post_id, auth_method=auth_method),
                    params={"fields": "id,permalink", "access_token": access_token},
                )
                return classify_meta_post_status_response(
                    client=client,
                    resp=resp,
                    verify_url=self._graph_url(ig_user_id, auth_method=auth_method),
                    access_token=access_token,
                    platform_label="Instagram",
                )
        except httpx.RequestError as exc:
            return {
                "supported": True,
                "exists": None,
                "state": "synchronization_failed",
                "error_code": "NETWORK_ERROR",
                "reason": f"Network error checking Instagram media: {exc}",
            }

    def delete_post_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
        post_format: str | None = None,
    ) -> dict[str, Any]:
        return {
            "supported": False,
            "success": False,
            "error_code": "DELETE_UNSUPPORTED",
            "message": (
                "Instagram's official Graph API does not allow deleting published posts, Reels, or Stories via API. "
                "Open the original Instagram post to delete it manually, or remove it only from SocialSphere History."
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
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                self._graph_url(external_post_id),
                params={"fields": "like_count,comments_count", "access_token": access_token},
            )
            if resp.status_code >= 400:
                return AnalyticsOutcome(
                    supported=False,
                    unsupported_reason="Instagram insights inaccessible or unsupported for this media.",
                )
            data = resp.json()
            likes = data.get("like_count")
            comments = data.get("comments_count")

            views = None
            reach = None
            shares = None
            ins_resp = await client.get(
                self._graph_url(f"{external_post_id}/insights"),
                params={"metric": "views,reach,shares", "access_token": access_token},
            )
            if ins_resp.status_code >= 400:
                ins_resp = await client.get(
                    self._graph_url(f"{external_post_id}/insights"),
                    params={"metric": "reach,shares", "access_token": access_token},
                )
            if ins_resp.status_code == 200:
                for metric in ins_resp.json().get("data", []):
                    vals = metric.get("values", [])
                    if vals:
                        name = metric.get("name")
                        if name == "views":
                            views = vals[0].get("value")
                        elif name == "reach":
                            reach = vals[0].get("value")
                        elif name == "shares":
                            shares = vals[0].get("value")

        engagement = (
            sum(v for v in (likes, comments, shares) if isinstance(v, int))
            if any(isinstance(v, int) for v in (likes, comments, shares))
            else None
        )
        return AnalyticsOutcome(
            supported=True,
            likes=likes,
            comments=comments,
            shares=shares,
            views=views,
            impressions=views,
            reach=reach,
            engagement=engagement,
        )

    @staticmethod
    def _parse_int_metric(raw: Any) -> int | None:
        if raw is None or isinstance(raw, bool):
            return None
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _parse_float_metric(raw: Any) -> float | None:
        if raw is None or isinstance(raw, bool):
            return None
        try:
            return float(raw)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _extract_metric_scalar(cls, metric_obj: dict[str, Any]) -> Any:
        values = metric_obj.get("values")
        if isinstance(values, list) and values:
            first = values[0]
            if isinstance(first, dict) and "value" in first:
                return first.get("value")
        total_val = metric_obj.get("total_value")
        if isinstance(total_val, dict) and "value" in total_val:
            return total_val.get("value")
        return None

    @classmethod
    def _extract_metric_breakdowns(cls, metric_obj: dict[str, Any]) -> dict[str, int]:
        out: dict[str, int] = {}
        total_val = metric_obj.get("total_value")
        if not isinstance(total_val, dict):
            return out
        breakdowns = total_val.get("breakdowns")
        if not isinstance(breakdowns, list):
            return out
        for bd in breakdowns:
            if not isinstance(bd, dict):
                continue
            for res in bd.get("results") or []:
                if not isinstance(res, dict):
                    continue
                dims = res.get("dimension_values") or []
                label = " / ".join(str(d) for d in dims if d is not None).strip()
                if not label:
                    continue
                val = cls._parse_int_metric(res.get("value"))
                if val is not None:
                    out[label] = val
        return out

    async def _fetch_insights_map(
        self,
        client: httpx.AsyncClient,
        *,
        object_id: str,
        access_token: str,
        metrics: list[str],
        extra_params: dict[str, Any] | None = None,
        auth_method: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, Any]]:
        """Query Meta /{object_id}/insights returning (scalar_values, metric_errors, raw_objects)."""
        scalars: dict[str, Any] = {}
        errors: dict[str, dict[str, Any]] = {}
        raw_objs: dict[str, Any] = {}
        if not metrics:
            return scalars, errors, raw_objs

        base_params = {"access_token": access_token, **(extra_params or {})}
        insights_url = self._graph_url(f"{object_id}/insights", auth_method=auth_method)
        if len(metrics) > 1:
            resp = await client.get(
                insights_url,
                params={**base_params, "metric": ",".join(metrics)},
            )
            if resp.status_code == 200:
                for entry in resp.json().get("data", []):
                    name = str(entry.get("name") or "")
                    if not name:
                        continue
                    raw_objs[name] = entry
                    val = self._extract_metric_scalar(entry)
                    if val is not None:
                        scalars[name] = val
                return scalars, errors, raw_objs

        # Query individually in parallel so one unsupported metric never drops supported ones
        async def _fetch_single(
            metric_name: str,
        ) -> tuple[str, Any | None, dict[str, Any] | None, dict[str, Any] | None]:
            r = await client.get(
                insights_url,
                params={**base_params, "metric": metric_name},
            )
            if r.status_code == 200:
                rows = r.json().get("data", []) if r.content else []
                if rows:
                    entry = rows[0]
                    name = str(entry.get("name") or metric_name)
                    return name, self._extract_metric_scalar(entry), entry, None
                return metric_name, None, None, None
            graph_code, _, mapped_code, err_msg = parse_meta_graph_error(r)
            return (
                metric_name,
                None,
                None,
                {
                    "http_status": r.status_code,
                    "graph_code": graph_code,
                    "mapped_code": mapped_code,
                    "message": err_msg,
                },
            )

        results = await asyncio.gather(*(_fetch_single(m) for m in metrics))
        for name, val, entry, err in results:
            if entry is not None:
                raw_objs[name] = entry
            if val is not None:
                scalars[name] = val
            if err is not None:
                errors[name] = err
        return scalars, errors, raw_objs

    async def _probe_follower_breakdown(
        self,
        client: httpx.AsyncClient,
        *,
        external_post_id: str,
        access_token: str,
        metric: str,
        auth_method: str | None = None,
    ) -> tuple[dict[str, int] | None, str | None, str]:
        """Probe follower/non-follower breakdown; returns (data, reason, status)."""
        insights_url = self._graph_url(f"{external_post_id}/insights", auth_method=auth_method)
        probe_specs = (
            {"metric": metric, "breakdown": "follower_type", "metric_type": "total_value", "access_token": access_token},
            {"metric": metric, "breakdown": "follow_type", "metric_type": "total_value", "access_token": access_token},
        )
        resps = await asyncio.gather(*(client.get(insights_url, params=p) for p in probe_specs))

        # Fallback without metric_type if both total_value calls returned parameter errors
        saw_param_error = False
        saw_permission_error: str | None = None
        for resp in resps:
            if resp.status_code == 200:
                for entry in resp.json().get("data", []):
                    bd = self._extract_metric_breakdowns(entry)
                    if not bd:
                        continue
                    followers: int | None = None
                    non_followers: int | None = None
                    for raw_key, val in bd.items():
                        k_norm = raw_key.strip().lower().replace("-", "_").replace(" ", "_")
                        if "non_follower" in k_norm or "not_following" in k_norm or "unfollow" in k_norm:
                            non_followers = (non_followers or 0) + val
                        elif "follower" in k_norm or "following" in k_norm:
                            followers = (followers or 0) + val
                    if followers is not None or non_followers is not None:
                        return {
                            "followers": followers if followers is not None else 0,
                            "non_followers": non_followers if non_followers is not None else 0,
                        }, None, "available"
            else:
                gc, _, _, err_msg = parse_meta_graph_error(resp)
                if gc in (10, 200):
                    saw_permission_error = err_msg
                elif gc == 100:
                    saw_param_error = True

        if saw_param_error and not saw_permission_error:
            fallback_resp = await client.get(
                insights_url,
                params={"metric": metric, "breakdown": "follow_type", "access_token": access_token},
            )
            if fallback_resp.status_code == 200:
                for entry in fallback_resp.json().get("data", []):
                    bd = self._extract_metric_breakdowns(entry)
                    if not bd:
                        continue
                    followers = None
                    non_followers = None
                    for raw_key, val in bd.items():
                        k_norm = raw_key.strip().lower().replace("-", "_").replace(" ", "_")
                        if "non_follower" in k_norm or "not_following" in k_norm or "unfollow" in k_norm:
                            non_followers = (non_followers or 0) + val
                        elif "follower" in k_norm or "following" in k_norm:
                            followers = (followers or 0) + val
                    if followers is not None or non_followers is not None:
                        return {
                            "followers": followers if followers is not None else 0,
                            "non_followers": non_followers if non_followers is not None else 0,
                        }, None, "available"

        if saw_permission_error:
            return (
                None,
                f"Follower breakdown requires instagram_manage_insights permission ({saw_permission_error}).",
                "permission_required",
            )
        ver = self.settings.META_GRAPH_VERSION or "v22.0"
        return (
            None,
            f"Follower breakdown is not available for {metric} in Meta Graph API {ver}.",
            "unsupported",
        )

    async def _fetch_account_audience_demographics(
        self,
        client: httpx.AsyncClient,
        *,
        ig_user_id: str,
        access_token: str,
        auth_method: str | None = None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "account_level": True,
            "disclaimer": "Account audience demographics — not specific to this publication.",
            "eligible": False,
            "status": "unavailable",
            "metric_source": None,
            "timeframe": "this_month",
            "reason": None,
            "gender": [],
            "age": [],
            "country": [],
            "city": [],
        }
        candidate_metrics = ("follower_demographics", "reached_audience_demographics", "engaged_audience_demographics")
        last_reason: str | None = None
        last_status = "unavailable"
        breakdowns = ("gender", "age", "country", "city")
        insights_url = self._graph_url(f"{ig_user_id}/insights", auth_method=auth_method)

        for metric_name in candidate_metrics:
            for timeframe in ("this_month", "this_week"):
                resps = await asyncio.gather(
                    *(
                        client.get(
                            insights_url,
                            params={
                                "metric": metric_name,
                                "metric_type": "total_value",
                                "period": "lifetime",
                                "timeframe": timeframe,
                                "breakdown": breakdown,
                                "access_token": access_token,
                            },
                        )
                        for breakdown in breakdowns
                    )
                )
                dims_collected: dict[str, list[dict[str, Any]]] = {}
                got_any = False
                terminal_stop = False
                saw_200_empty = False
                for breakdown, resp in zip(breakdowns, resps, strict=True):
                    if resp.status_code != 200:
                        gc, _, _, err_msg = parse_meta_graph_error(resp)
                        last_reason = err_msg
                        low = err_msg.lower()
                        if gc in (10, 190, 200):
                            last_status = "permission_required"
                            terminal_stop = True
                        elif "fewer than 100" in low or "not enough follower" in low or "enough demographic" in low:
                            last_status = "insufficient_audience"
                            terminal_stop = True
                        elif gc == 100:
                            last_status = "unsupported"
                        continue
                    data_rows = resp.json().get("data", [])
                    parsed_map: dict[str, int] = {}
                    for entry in data_rows:
                        parsed_map.update(self._extract_metric_breakdowns(entry))
                    if parsed_map:
                        total = sum(v for v in parsed_map.values() if v > 0)
                        items_list = []
                        for label, val in sorted(
                            parsed_map.items(), key=lambda kv: kv[1], reverse=True
                        )[:10]:
                            pct = round((val / total) * 100.0, 1) if total > 0 else 0.0
                            items_list.append({"label": label, "value": val, "pct": pct})
                        dims_collected[breakdown] = items_list
                        got_any = True
                    else:
                        saw_200_empty = True
                if got_any:
                    result["eligible"] = True
                    result["status"] = "available"
                    result["metric_source"] = metric_name
                    result["timeframe"] = timeframe
                    result["reason"] = None
                    for key in breakdowns:
                        result[key] = dims_collected.get(key, [])
                    return result
                if terminal_stop:
                    result["status"] = last_status
                    if last_status == "permission_required":
                        result["reason"] = (
                            f"Audience demographics require instagram_manage_insights permission ({last_reason}). Reconnect this account."
                        )
                    elif last_status == "insufficient_audience":
                        result["reason"] = (
                            f"Insufficient audience size — Meta requires at least 100 followers or 100 reached/engaged accounts in the selected timeframe ({last_reason})."
                        )
                    else:
                        result["reason"] = (
                            last_reason
                            or "Audience demographics require >=100 followers/engagements and instagram_manage_insights permission."
                        )
                    return result
                if saw_200_empty and last_status == "unavailable":
                    last_status = "insufficient_audience"
                    last_reason = (
                        "Insufficient audience data — Meta returned empty demographic breakdowns (requires >=100 followers or reached/engaged accounts)."
                    )

        result["status"] = last_status
        result["reason"] = (
            last_reason
            or "Audience demographics require >=100 followers/engagements and instagram_manage_insights permission."
        )
        return result

    def _missing_insights_permission_details(
        self,
        *,
        verified_scopes: list[str] | None,
        auth_method: str | None,
        has_insights_scope: bool | None,
    ) -> tuple[list[str], str]:
        is_ig_login = auth_method == "instagram_login"
        basic_perm = "instagram_business_basic" if is_ig_login else "instagram_basic"
        ins_perm = "instagram_business_manage_insights" if is_ig_login else "instagram_manage_insights"
        missing: list[str] = [ins_perm]
        if verified_scopes is not None and basic_perm not in verified_scopes and "instagram_basic" not in verified_scopes:
            missing = [basic_perm, ins_perm]
        if has_insights_scope is False:
            scope_summary = ", ".join(verified_scopes or []) or "none"
            cfg_hint = (
                f" Configuration ID {self.settings.INSTAGRAM_CONFIG_ID}"
                if not is_ig_login and self.settings.INSTAGRAM_CONFIG_ID
                else ""
            )
            reason = (
                f"Meta access token does not include {ins_perm} "
                f"(granted: {scope_summary}). Add {ins_perm} inside "
                f"{'Instagram Login' if is_ig_login else f'Facebook Login for Business{cfg_hint}'} "
                f"in Meta App Dashboard and click Reconnect Account."
            )
        else:
            reason = f"Instagram insights permission ({ins_perm}) is required. Reconnect this account."
        return missing, reason

    async def fetch_detailed_media_insights(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
        post_format: str | None = None,
        published_at: datetime | None = None,
        include_audience: bool = True,
    ) -> AnalyticsOutcome:
        """Fetch Graph API normalized Instagram media details, insights, breakdowns, and account demographics."""
        api_version = self.settings.META_GRAPH_VERSION or "v22.0"
        auth_method = str((account.get("metadata") or {}).get("auth_method") or "unified_login")
        fmt_hint = (post_format or "").lower().strip()
        is_story_hint = fmt_hint == "story"
        age_hours: float | None = None
        if published_at is not None:
            age_hours = max(0.0, (utc_now() - published_at).total_seconds() / 3600.0)

        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                fields_full = (
                    "id,media_type,media_product_type,permalink,media_url,thumbnail_url,timestamp"
                    if is_story_hint
                    else "id,media_type,media_product_type,caption,permalink,media_url,thumbnail_url,timestamp,like_count,comments_count,children{id,media_type,media_url,thumbnail_url}"
                )
                verified_scopes, node_resp = await asyncio.gather(
                    self.fetch_granted_scopes(access_token, client=client, auth_method=auth_method),
                    client.get(
                        self._graph_url(external_post_id, auth_method=auth_method),
                        params={"fields": fields_full, "access_token": access_token},
                    ),
                )
                has_insights_scope = (
                    None
                    if verified_scopes is None
                    else any(
                        s in verified_scopes
                        for s in (
                            "instagram_manage_insights",
                            "instagram_business_manage_insights",
                        )
                    )
                )
                if node_resp.status_code == 400 and not is_story_hint:
                    gc_pre, _, _, _ = parse_meta_graph_error(node_resp)
                    if gc_pre == 100:
                        node_resp = await client.get(
                            self._graph_url(external_post_id, auth_method=auth_method),
                            params={
                                "fields": "id,media_type,media_product_type,permalink,media_url,thumbnail_url,timestamp",
                                "access_token": access_token,
                            },
                        )

                if node_resp.status_code >= 400:
                    graph_code, subcode, mapped_code, err_msg = parse_meta_graph_error(node_resp)
                    if graph_code == 190:
                        return AnalyticsOutcome(
                            supported=False,
                            error_code="META_TOKEN_EXPIRED",
                            permission_required=(
                                ["instagram_business_basic", "instagram_business_manage_insights"]
                                if auth_method == "instagram_login"
                                else ["instagram_basic", "instagram_manage_insights"]
                            ),
                            verified_scopes=verified_scopes,
                            unsupported_reason="Instagram access token expired. Reconnect your account.",
                            preserve_cached_on_failure=True,
                            provider_api_version=api_version,
                        )
                    if mapped_code == "META_RATE_LIMITED" or node_resp.status_code >= 500:
                        return AnalyticsOutcome(
                            supported=False,
                            error_code=mapped_code,
                            verified_scopes=verified_scopes,
                            unsupported_reason=f"Temporary Instagram API error: {err_msg}",
                            temporary_failure=True,
                            preserve_cached_on_failure=True,
                            provider_api_version=api_version,
                        )
                    if (
                        graph_code in (10, 200) or (graph_code == 100 and subcode == 33)
                    ) and has_insights_scope is False:
                        missing_ins, denied_reason = self._missing_insights_permission_details(
                            verified_scopes=verified_scopes,
                            auth_method=auth_method,
                            has_insights_scope=has_insights_scope,
                        )
                        return AnalyticsOutcome(
                            supported=False,
                            error_code="META_PERMISSION_DENIED",
                            permission_required=missing_ins,
                            verified_scopes=verified_scopes,
                            unsupported_reason=denied_reason,
                            preserve_cached_on_failure=True,
                            provider_api_version=api_version,
                        )
                    if is_story_hint and (
                        node_resp.status_code == 404
                        or graph_code in (24, 100)
                        or "does not exist" in err_msg.lower()
                        or (age_hours is not None and age_hours >= 24.0)
                    ):
                        return AnalyticsOutcome(
                            supported=False,
                            story_status="expired",
                            error_code="STORY_EXPIRED",
                            verified_scopes=verified_scopes,
                            unsupported_reason=(
                                "Story expired (Instagram Stories expire after 24 hours; live insights are no longer returned by Meta)."
                            ),
                            preserve_cached_on_failure=True,
                            provider_api_version=api_version,
                        )
                    if graph_code in (10, 200):
                        return AnalyticsOutcome(
                            supported=False,
                            error_code="META_PERMISSION_DENIED",
                            permission_required=(
                                ["instagram_business_basic", "instagram_business_manage_insights"]
                                if auth_method == "instagram_login"
                                else ["instagram_basic", "instagram_manage_insights"]
                            ),
                            verified_scopes=verified_scopes,
                            unsupported_reason=(
                                f"Instagram insights require missing permissions ({err_msg}). Reconnect the account."
                            ),
                            preserve_cached_on_failure=True,
                            provider_api_version=api_version,
                        )
                    if (
                        not is_story_hint
                        and verified_scopes is not None
                        and (node_resp.status_code == 404 or graph_code == 24 or (graph_code == 100 and subcode == 33))
                    ):
                        return AnalyticsOutcome(
                            supported=False,
                            external_post_deleted=True,
                            error_code="PUBLICATION_DELETED_EXTERNALLY",
                            verified_scopes=verified_scopes,
                            unsupported_reason="This Instagram publication no longer exists and appears to have been deleted.",
                            preserve_cached_on_failure=True,
                            provider_api_version=api_version,
                        )
                    return AnalyticsOutcome(
                        supported=False,
                        error_code=mapped_code,
                        verified_scopes=verified_scopes,
                        unsupported_reason=f"Instagram media unavailable ({err_msg}).",
                        preserve_cached_on_failure=True,
                        provider_api_version=api_version,
                    )

                node = node_resp.json() if node_resp.content else {}
                raw_product = str(node.get("media_product_type") or "").upper()
                raw_type = str(node.get("media_type") or "").upper()
                children_raw = (
                    (node.get("children") or {}).get("data", [])
                    if isinstance(node.get("children"), dict)
                    else []
                )

                if fmt_hint == "story" or raw_product == "STORY":
                    content_kind = "story"
                elif fmt_hint == "reel" or raw_product == "REELS" or (
                    raw_type == "VIDEO" and raw_product != "FEED"
                ):
                    content_kind = "reel"
                elif raw_type == "CAROUSEL_ALBUM" or len(children_raw) > 0:
                    content_kind = "carousel"
                else:
                    content_kind = "post"

                provider_media = {
                    "id": node.get("id") or external_post_id,
                    "media_type": raw_type or None,
                    "media_product_type": raw_product or None,
                    "permalink": node.get("permalink"),
                    "media_url": node.get("media_url"),
                    "thumbnail_url": node.get("thumbnail_url"),
                    "caption": node.get("caption"),
                    "timestamp": node.get("timestamp"),
                    "children": [
                        {
                            "id": str(ch.get("id") or ""),
                            "media_type": str(ch.get("media_type") or "IMAGE").lower(),
                            "media_url": ch.get("media_url"),
                            "thumbnail_url": ch.get("thumbnail_url"),
                        }
                        for ch in children_raw
                        if isinstance(ch, dict)
                    ],
                }

                availability: dict[str, dict[str, Any]] = {}
                likes = self._parse_int_metric(node.get("like_count"))
                comments = self._parse_int_metric(node.get("comments_count"))
                shares: int | None = None
                saves: int | None = None
                reposts: int | None = None
                views: int | None = None
                reach: int | None = None
                total_interactions: int | None = None
                profile_visits: int | None = None
                follows: int | None = None
                profile_activity: int | None = None
                profile_activity_bd: dict[str, int] = {}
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
                views_breakdown: dict[str, int] | None = None
                interactions_breakdown: dict[str, int] | None = None
                top_sources: list[dict[str, Any]] = []
                story_status: str | None = None
                ins_errors: dict[str, dict[str, Any]] = {}

                if has_insights_scope is False:
                    missing_ins_perms, denied_reason = self._missing_insights_permission_details(
                        verified_scopes=verified_scopes,
                        auth_method=auth_method,
                        has_insights_scope=has_insights_scope,
                    )
                    fast_avail: dict[str, dict[str, Any]] = {}
                    for k, val in (("likes", likes), ("comments", comments)):
                        fast_avail[k] = (
                            {"status": "available", "reason": None, "source_metric": k}
                            if val is not None
                            else {
                                "status": "unavailable",
                                "reason": f"Not applicable or unavailable for {content_kind}.",
                                "source_metric": k,
                            }
                        )
                    for k in ("views", "reach", "shares", "saves", "reposts", "total_interactions", "profile_visits", "follows", "replies", "profile_activity"):
                        fast_avail[k] = {
                            "status": "permission_required",
                            "reason": denied_reason,
                            "source_metric": "saved" if k == "saves" else k,
                        }
                    fast_avail["views_follower_breakdown"] = {
                        "status": "permission_required",
                        "reason": denied_reason,
                        "source_metric": "views(breakdown=follower_type)",
                    }
                    fast_avail["interactions_follower_breakdown"] = {
                        "status": "permission_required",
                        "reason": denied_reason,
                        "source_metric": "total_interactions(breakdown=follower_type)",
                    }
                    included_parts = [
                        (name, val)
                        for name, val in (("likes", likes), ("comments", comments))
                        if isinstance(val, int)
                    ]
                    calc_tot = sum(v for _, v in included_parts) if included_parts else None
                    return AnalyticsOutcome(
                        supported=False,
                        unsupported_reason=denied_reason,
                        error_code="META_PERMISSION_DENIED",
                        permission_required=missing_ins_perms,
                        verified_scopes=verified_scopes,
                        preserve_cached_on_failure=True,
                        likes=likes,
                        comments=comments,
                        total_interactions=calc_tot,
                        interactions_is_calculated=calc_tot is not None,
                        interactions_included_metrics=[n for n, _ in included_parts],
                        engagement=calc_tot,
                        audience_demographics={
                            "account_level": True,
                            "disclaimer": "Account audience demographics — not specific to this publication.",
                            "eligible": False,
                            "status": "permission_required",
                            "metric_source": None,
                            "timeframe": None,
                            "reason": denied_reason,
                            "gender": [],
                            "age": [],
                            "country": [],
                            "city": [],
                        },
                        metric_availability=fast_avail,
                        provider_media=provider_media,
                        story_status=(
                            "expired"
                            if (content_kind == "story" and age_hours is not None and age_hours >= 24.0)
                            else ("active" if content_kind == "story" else None)
                        ),
                        data_source="meta_graph_api",
                        provider_api_version=api_version,
                    )

                async def _noop_map() -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, Any]]:
                    return {}, {}, {}

                async def _noop_bd() -> tuple[dict[str, int] | None, str | None, str]:
                    return None, None, "unavailable"

                async def _noop_demographics() -> dict[str, Any] | None:
                    return None

                if content_kind == "story":
                    core_task = self._fetch_insights_map(
                        client,
                        object_id=external_post_id,
                        access_token=access_token,
                        metrics=["views", "reach", "replies", "shares", "total_interactions"],
                        auth_method=auth_method,
                    )
                    extra_task = self._fetch_insights_map(
                        client,
                        object_id=external_post_id,
                        access_token=access_token,
                        metrics=["profile_visits", "follows"],
                        auth_method=auth_method,
                    )
                    nav_task = self._fetch_insights_map(
                        client,
                        object_id=external_post_id,
                        access_token=access_token,
                        metrics=["navigation"],
                        extra_params={
                            "breakdown": "story_navigation_action_type",
                            "metric_type": "total_value",
                        },
                        auth_method=auth_method,
                    )
                    pa_task = self._fetch_insights_map(
                        client,
                        object_id=external_post_id,
                        access_token=access_token,
                        metrics=["profile_activity"],
                        extra_params={"breakdown": "action_type", "metric_type": "total_value"},
                        auth_method=auth_method,
                    )
                    v_bd_task = _noop_bd()
                    i_bd_task = _noop_bd()
                    src_task = _noop_map()
                elif content_kind == "reel":
                    core_task = self._fetch_insights_map(
                        client,
                        object_id=external_post_id,
                        access_token=access_token,
                        metrics=["views", "reach", "likes", "comments", "shares", "saved", "total_interactions"],
                        auth_method=auth_method,
                    )
                    extra_task = self._fetch_insights_map(
                        client,
                        object_id=external_post_id,
                        access_token=access_token,
                        metrics=[
                            "ig_reels_avg_watch_time",
                            "ig_reels_video_view_total_time",
                            "reels_skip_rate",
                            "clips_replays_count",
                            "reposts",
                            "profile_visits",
                            "follows",
                        ],
                        auth_method=auth_method,
                    )
                    nav_task = _noop_map()
                    pa_task = self._fetch_insights_map(
                        client,
                        object_id=external_post_id,
                        access_token=access_token,
                        metrics=["profile_activity"],
                        extra_params={"breakdown": "action_type", "metric_type": "total_value"},
                        auth_method=auth_method,
                    )
                    v_bd_task = self._probe_follower_breakdown(
                        client,
                        external_post_id=external_post_id,
                        access_token=access_token,
                        metric="views",
                        auth_method=auth_method,
                    )
                    i_bd_task = self._probe_follower_breakdown(
                        client,
                        external_post_id=external_post_id,
                        access_token=access_token,
                        metric="total_interactions",
                        auth_method=auth_method,
                    )
                    src_task = self._fetch_insights_map(
                        client,
                        object_id=external_post_id,
                        access_token=access_token,
                        metrics=["views"],
                        extra_params={"breakdown": "surface_type", "metric_type": "total_value"},
                        auth_method=auth_method,
                    )
                else:
                    core_task = self._fetch_insights_map(
                        client,
                        object_id=external_post_id,
                        access_token=access_token,
                        metrics=["views", "reach", "saved", "shares", "total_interactions"],
                        auth_method=auth_method,
                    )
                    extra_task = self._fetch_insights_map(
                        client,
                        object_id=external_post_id,
                        access_token=access_token,
                        metrics=["likes", "comments", "reposts", "profile_visits", "follows"],
                        auth_method=auth_method,
                    )
                    nav_task = _noop_map()
                    pa_task = self._fetch_insights_map(
                        client,
                        object_id=external_post_id,
                        access_token=access_token,
                        metrics=["profile_activity"],
                        extra_params={"breakdown": "action_type", "metric_type": "total_value"},
                        auth_method=auth_method,
                    )
                    v_bd_task = self._probe_follower_breakdown(
                        client,
                        external_post_id=external_post_id,
                        access_token=access_token,
                        metric="views",
                        auth_method=auth_method,
                    )
                    i_bd_task = self._probe_follower_breakdown(
                        client,
                        external_post_id=external_post_id,
                        access_token=access_token,
                        metric="total_interactions",
                        auth_method=auth_method,
                    )
                    src_task = self._fetch_insights_map(
                        client,
                        object_id=external_post_id,
                        access_token=access_token,
                        metrics=["views"],
                        extra_params={"breakdown": "surface_type", "metric_type": "total_value"},
                        auth_method=auth_method,
                    )

                demo_task = (
                    self._fetch_account_audience_demographics(
                        client,
                        ig_user_id=str(account["platform_account_id"]),
                        access_token=access_token,
                        auth_method=auth_method,
                    )
                    if include_audience and account.get("platform_account_id")
                    else _noop_demographics()
                )

                g1 = asyncio.gather(core_task, extra_task, nav_task, pa_task)
                g2 = asyncio.gather(v_bd_task, i_bd_task, src_task, demo_task)
                (
                    (
                        (scalars, err_core, _),
                        (extra_s, err_extra, _),
                        (_, err_nav, nav_raw),
                        (pa_s, _, pa_raw),
                    ),
                    (
                        (views_breakdown, v_bd_err, v_bd_status),
                        (interactions_breakdown, i_bd_err, i_bd_status),
                        (_, _, src_raw),
                        audience_demographics,
                    ),
                ) = await asyncio.gather(g1, g2)

                ins_errors.update(err_core)
                ins_errors.update(err_extra)

                if content_kind == "story":
                    views = self._parse_int_metric(scalars.get("views"))
                    reach = self._parse_int_metric(scalars.get("reach"))
                    replies = self._parse_int_metric(scalars.get("replies"))
                    shares = self._parse_int_metric(scalars.get("shares"))
                    total_interactions = self._parse_int_metric(scalars.get("total_interactions"))
                    profile_visits = self._parse_int_metric(extra_s.get("profile_visits"))
                    follows = self._parse_int_metric(extra_s.get("follows"))

                    # Retry Story navigation without metric_type=total_value if parameter was rejected
                    if "navigation" not in nav_raw and (err_nav.get("navigation") or {}).get("graph_code") == 100:
                        _, err_nav, nav_raw = await self._fetch_insights_map(
                            client,
                            object_id=external_post_id,
                            access_token=access_token,
                            metrics=["navigation"],
                            extra_params={"breakdown": "story_navigation_action_type"},
                            auth_method=auth_method,
                        )

                    if "navigation" in nav_raw:
                        nav_bd = self._extract_metric_breakdowns(nav_raw["navigation"])
                        for raw_act, val in nav_bd.items():
                            act_norm = raw_act.strip().lower()
                            if "tap_forward" in act_norm or act_norm == "forward":
                                taps_forward = val
                            elif "tap_back" in act_norm or act_norm == "back":
                                taps_back = val
                            elif "swipe_forward" in act_norm or "next_story" in act_norm:
                                swipe_forward = val
                            elif "exit" in act_norm:
                                exits = val
                        nav_scalar = self._parse_int_metric(
                            self._extract_metric_scalar(nav_raw["navigation"])
                        )
                        parts = [v for v in (taps_forward, taps_back, swipe_forward, exits) if v is not None]
                        navigation_total = nav_scalar if nav_scalar is not None else (sum(parts) if parts else None)
                    else:
                        ins_errors.update(err_nav)

                    if any(
                        e.get("graph_code") == 10 and "enough viewers" in str(e.get("message", "")).lower()
                        for e in ins_errors.values()
                    ):
                        story_status = "active" if (age_hours is None or age_hours < 24.0) else "expired"
                        return AnalyticsOutcome(
                            supported=False,
                            story_status=story_status,
                            provider_media=provider_media,
                            error_code="STORY_INSUFFICIENT_VIEWERS",
                            verified_scopes=verified_scopes,
                            unsupported_reason=(
                                "Story needs at least 5 viewers before Meta Graph API returns Story insights."
                            ),
                            preserve_cached_on_failure=True,
                            provider_api_version=api_version,
                        )
                    story_status = "expired" if (age_hours is not None and age_hours >= 24.0) else "active"
                    if (
                        views is None
                        and reach is None
                        and ins_errors
                        and (
                            story_status == "expired"
                            or any(
                                "24 hours" in str(e.get("message", "")).lower()
                                or "expired" in str(e.get("message", "")).lower()
                                for e in ins_errors.values()
                            )
                        )
                    ):
                        return AnalyticsOutcome(
                            supported=False,
                            story_status="expired",
                            provider_media=provider_media,
                            error_code="STORY_EXPIRED",
                            verified_scopes=verified_scopes,
                            unsupported_reason=(
                                "Story expired (Instagram Stories expire after 24 hours; live insights are no longer returned by Meta)."
                            ),
                            preserve_cached_on_failure=True,
                            provider_api_version=api_version,
                        )

                elif content_kind == "reel":
                    views = self._parse_int_metric(scalars.get("views"))
                    reach = self._parse_int_metric(scalars.get("reach"))
                    likes = self._parse_int_metric(scalars.get("likes")) if "likes" in scalars else likes
                    comments = self._parse_int_metric(scalars.get("comments")) if "comments" in scalars else comments
                    shares = self._parse_int_metric(scalars.get("shares"))
                    saves = self._parse_int_metric(scalars.get("saved"))
                    total_interactions = self._parse_int_metric(scalars.get("total_interactions"))
                    avg_watch_time_ms = self._parse_int_metric(extra_s.get("ig_reels_avg_watch_time"))
                    total_watch_time_ms = self._parse_int_metric(extra_s.get("ig_reels_video_view_total_time"))
                    skip_rate = self._parse_float_metric(extra_s.get("reels_skip_rate"))
                    replays = self._parse_int_metric(extra_s.get("clips_replays_count"))
                    reposts = self._parse_int_metric(extra_s.get("reposts"))
                    profile_visits = self._parse_int_metric(extra_s.get("profile_visits"))
                    follows = self._parse_int_metric(extra_s.get("follows"))
                else:
                    views = self._parse_int_metric(scalars.get("views"))
                    reach = self._parse_int_metric(scalars.get("reach"))
                    saves = self._parse_int_metric(scalars.get("saved"))
                    shares = self._parse_int_metric(scalars.get("shares"))
                    total_interactions = self._parse_int_metric(scalars.get("total_interactions"))
                    if "likes" in extra_s:
                        likes = self._parse_int_metric(extra_s.get("likes"))
                    if "comments" in extra_s:
                        comments = self._parse_int_metric(extra_s.get("comments"))
                    reposts = self._parse_int_metric(extra_s.get("reposts"))
                    profile_visits = self._parse_int_metric(extra_s.get("profile_visits"))
                    follows = self._parse_int_metric(extra_s.get("follows"))

                if "profile_activity" in pa_raw:
                    profile_activity_bd = self._extract_metric_breakdowns(pa_raw["profile_activity"])
                    profile_activity = self._parse_int_metric(pa_s.get("profile_activity"))

                if content_kind in ("post", "carousel", "reel"):
                    availability["views_follower_breakdown"] = {
                        "status": v_bd_status,
                        "reason": v_bd_err,
                        "source_metric": "views(breakdown=follower_type)",
                    }
                    availability["interactions_follower_breakdown"] = {
                        "status": i_bd_status,
                        "reason": i_bd_err,
                        "source_metric": "total_interactions(breakdown=follower_type)",
                    }

                    if "views" in src_raw:
                        src_bd = self._extract_metric_breakdowns(src_raw["views"])
                        total_src = sum(v for v in src_bd.values() if v > 0)
                        top_sources = [
                            {
                                "label": lbl.replace("_", " ").title(),
                                "value": val,
                                "pct": round((val / total_src) * 100.0, 1) if total_src > 0 else 0.0,
                            }
                            for lbl, val in sorted(src_bd.items(), key=lambda kv: kv[1], reverse=True)
                        ]

                # Profile activity summary ONLY from non-null components
                if profile_activity is None:
                    prof_parts = [v for v in (profile_visits, follows) if isinstance(v, int)]
                    if prof_parts:
                        profile_activity = sum(prof_parts)
                    elif profile_activity_bd:
                        profile_activity = sum(profile_activity_bd.values())

                # Native total_interactions preferred; explicit calculated fallback only when available components exist
                interactions_is_calculated = False
                interactions_included_metrics: list[str] = []
                eng_pairs = (
                    (("replies", replies), ("shares", shares))
                    if content_kind == "story"
                    else (
                        ("likes", likes),
                        ("comments", comments),
                        ("shares", shares),
                        ("saves", saves),
                        ("reposts", reposts),
                    )
                )
                if total_interactions is None:
                    included_pairs = [(n, v) for n, v in eng_pairs if isinstance(v, int)]
                    if included_pairs:
                        total_interactions = sum(v for _, v in included_pairs)
                        interactions_is_calculated = True
                        interactions_included_metrics = [n for n, _ in included_pairs]
                else:
                    interactions_included_metrics = [n for n, v in eng_pairs if isinstance(v, int)]

                # Populate explicit availability status map
                metric_values: dict[str, int | float | None] = {
                    "views": views,
                    "reach": reach,
                    "likes": likes,
                    "comments": comments,
                    "shares": shares,
                    "saves": saves,
                    "reposts": reposts,
                    "total_interactions": total_interactions,
                    "profile_visits": profile_visits,
                    "follows": follows,
                    "profile_activity": profile_activity,
                    "replies": replies,
                    "exits": exits,
                    "taps_forward": taps_forward,
                    "taps_back": taps_back,
                    "swipe_forward": swipe_forward,
                    "navigation_total": navigation_total,
                    "avg_watch_time_ms": avg_watch_time_ms,
                    "total_watch_time_ms": total_watch_time_ms,
                    "skip_rate": skip_rate,
                    "replays": replays,
                }
                meta_name_lookup = {"saves": "saved"}
                for key, m_val in metric_values.items():
                    src_name = meta_name_lookup.get(key, key)
                    if m_val is not None:
                        availability[key] = {
                            "status": "available",
                            "reason": (
                                f"Partial/available interactions calculated from: {', '.join(interactions_included_metrics)}"
                                if key == "total_interactions" and interactions_is_calculated
                                else None
                            ),
                            "source_metric": src_name,
                        }
                    elif src_name in ins_errors or key in ins_errors:
                        err_info = ins_errors.get(src_name) or ins_errors.get(key) or {}
                        gc = err_info.get("graph_code")
                        mc = err_info.get("mapped_code")
                        if gc in (10, 200) or mc == "META_PERMISSION_DENIED":
                            st = "permission_required"
                        elif mc in ("META_RATE_LIMITED", "META_SERVER_ERROR"):
                            st = "temporarily_failed"
                        else:
                            st = "unsupported"
                        availability[key] = {
                            "status": st,
                            "reason": err_info.get("message") or f"{key} is not exposed for {content_kind} in {api_version}.",
                            "source_metric": src_name,
                        }
                    else:
                        availability[key] = {
                            "status": "unavailable",
                            "reason": f"Not applicable or unavailable for {content_kind}.",
                            "source_metric": src_name,
                        }

                # Check if permission errors denied all insights
                all_insights_denied = (
                    views is None
                    and reach is None
                    and any(
                        (e.get("graph_code") in (10, 200))
                        and "enough viewers" not in str(e.get("message", "")).lower()
                        for e in ins_errors.values()
                    )
                )
                final_missing_perms: list[str] = []
                final_denied_reason: str | None = None
                if all_insights_denied:
                    final_missing_perms, final_denied_reason = self._missing_insights_permission_details(
                        verified_scopes=verified_scopes,
                        auth_method=auth_method,
                        has_insights_scope=has_insights_scope,
                    )

                return AnalyticsOutcome(
                    supported=not all_insights_denied,
                    unsupported_reason=final_denied_reason,
                    error_code="META_PERMISSION_DENIED" if all_insights_denied else None,
                    permission_required=final_missing_perms,
                    verified_scopes=verified_scopes,
                    preserve_cached_on_failure=all_insights_denied,
                    likes=likes,
                    comments=comments,
                    shares=shares,
                    saves=saves,
                    reposts=reposts,
                    views=views,
                    impressions=views,
                    reach=reach,
                    engagement=total_interactions,
                    total_interactions=total_interactions,
                    interactions_is_calculated=interactions_is_calculated,
                    interactions_included_metrics=interactions_included_metrics,
                    profile_visits=profile_visits,
                    follows=follows,
                    profile_activity=profile_activity,
                    profile_activity_breakdown=profile_activity_bd,
                    replies=replies,
                    exits=exits,
                    taps_forward=taps_forward,
                    taps_back=taps_back,
                    swipe_forward=swipe_forward,
                    navigation_total=navigation_total,
                    avg_watch_time_ms=avg_watch_time_ms,
                    total_watch_time_ms=total_watch_time_ms,
                    skip_rate=skip_rate,
                    replays=replays,
                    views_breakdown=views_breakdown,
                    interactions_breakdown=interactions_breakdown,
                    top_sources_of_views=top_sources,
                    audience_demographics=audience_demographics,
                    metric_availability=availability,
                    provider_media=provider_media,
                    story_status=story_status,
                    data_source="meta_graph_api",
                    provider_api_version=api_version,
                )
        except httpx.RequestError as exc:
            return AnalyticsOutcome(
                supported=False,
                error_code="NETWORK_ERROR",
                unsupported_reason=f"Network error contacting Instagram Graph API: {exc}",
                temporary_failure=True,
                preserve_cached_on_failure=True,
                provider_api_version=api_version,
            )

    async def fetch_media_comments(
        self,
        *,
        access_token: str,
        external_post_id: str,
        limit: int = 25,
        after: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "fields": "id,text,timestamp,hidden,from{id,username},replies{id,text,timestamp,hidden,from{id,username}}",
            "limit": max(1, min(limit, 50)),
            "access_token": access_token,
        }
        if after:
            params["after"] = after
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(
                    self._graph_url(f"{external_post_id}/comments"),
                    params=params,
                )
        except httpx.RequestError as exc:
            return {
                "supported": False,
                "permission_required": False,
                "reason": f"Network error fetching Instagram comments: {exc}",
                "items": [],
                "next_cursor": None,
                "has_more": False,
            }

        if resp.status_code >= 400:
            graph_code, _, _, err_msg = parse_meta_graph_error(resp)
            perm_err = graph_code in (10, 190, 200)
            return {
                "supported": False,
                "permission_required": perm_err,
                "reason": (
                    f"Comments unavailable — missing instagram_manage_comments permission or expired token ({err_msg})."
                    if perm_err
                    else f"Unable to fetch Instagram comments ({err_msg})."
                ),
                "items": [],
                "next_cursor": None,
                "has_more": False,
            }

        body = resp.json() if resp.content else {}
        raw_items = body.get("data", []) if isinstance(body, dict) else []
        parsed_items = []
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            from_raw = entry.get("from")
            from_obj: dict[str, Any] = from_raw if isinstance(from_raw, dict) else {}
            replies_raw = (
                (entry.get("replies") or {}).get("data", [])
                if isinstance(entry.get("replies"), dict)
                else []
            )
            parsed_replies = []
            for rep in replies_raw:
                if not isinstance(rep, dict):
                    continue
                rep_from_raw = rep.get("from")
                rep_from: dict[str, Any] = rep_from_raw if isinstance(rep_from_raw, dict) else {}
                parsed_replies.append(
                    {
                        "id": str(rep.get("id") or ""),
                        "username": rep_from.get("username"),
                        "text": str(rep.get("text") or ""),
                        "timestamp": rep.get("timestamp"),
                        "hidden": bool(rep.get("hidden", False)),
                    }
                )
            parsed_items.append(
                {
                    "id": str(entry.get("id") or ""),
                    "username": from_obj.get("username"),
                    "text": str(entry.get("text") or ""),
                    "timestamp": entry.get("timestamp"),
                    "hidden": bool(entry.get("hidden", False)),
                    "replies": parsed_replies,
                }
            )
        paging_raw = body.get("paging") if isinstance(body, dict) else None
        paging = paging_raw if isinstance(paging_raw, dict) else None
        cursors_raw = paging.get("cursors") if paging is not None else None
        cursors = cursors_raw if isinstance(cursors_raw, dict) else None
        next_cursor = (
            str(cursors.get("after"))
            if cursors is not None and cursors.get("after") and paging is not None and paging.get("next")
            else None
        )
        return {
            "supported": True,
            "permission_required": False,
            "reason": None,
            "items": parsed_items,
            "next_cursor": next_cursor,
            "has_more": bool(next_cursor),
        }

    async def reply_to_comment(
        self,
        *,
        access_token: str,
        comment_id: str,
        message: str,
    ) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                self._graph_url(f"{comment_id}/replies"),
                data={"message": message.strip(), "access_token": access_token},
            )
        if resp.status_code >= 400:
            _, _, mapped_code, err_msg = parse_meta_graph_error(resp)
            raise ExternalProviderException(
                message=f"Instagram comment reply failed: {err_msg}",
                code=mapped_code,
                status_code=403 if mapped_code == "META_PERMISSION_DENIED" else 502,
            )
        return {"id": str((resp.json() or {}).get("id") or ""), "success": True}

    async def moderate_comment(
        self,
        *,
        access_token: str,
        comment_id: str,
        action: str,
    ) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            if action in ("hide", "unhide"):
                resp = await client.post(
                    self._graph_url(comment_id),
                    data={
                        "hidden": "true" if action == "hide" else "false",
                        "access_token": access_token,
                    },
                )
            elif action == "delete":
                resp = await client.delete(
                    self._graph_url(comment_id),
                    params={"access_token": access_token},
                )
            else:
                raise UnsupportedFeatureException(message=f"Unsupported comment action '{action}'.")
        if resp.status_code >= 400:
            _, _, mapped_code, err_msg = parse_meta_graph_error(resp)
            raise ExternalProviderException(
                message=f"Instagram comment moderation failed: {err_msg}",
                code=mapped_code,
                status_code=403 if mapped_code == "META_PERMISSION_DENIED" else 502,
            )
        return {"success": True, "action": action}
