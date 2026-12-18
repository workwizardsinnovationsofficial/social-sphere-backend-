import asyncio
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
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
from app.integrations.google.oauth import (
    build_google_auth_url,
    exchange_google_code,
    refresh_google_token_async,
    refresh_google_token_sync,
)
from app.utils.time import utc_now

_YT_TRAFFIC_LABELS: dict[str, str] = {
    "YT_SEARCH": "YouTube Search",
    "RELATED_VIDEO": "Suggested Videos",
    "SHORTS": "Shorts Feed",
    "BROWSE": "Browse Features",
    "SUBSCRIBER": "Subscriptions",
    "EXT_URL": "External Links",
    "NO_LINK_OTHER": "Direct / Unknown",
    "YT_CHANNEL": "Channel Pages",
    "NOTIFICATION": "Notifications",
    "PLAYLIST": "Playlists",
    "YT_OTHER_PAGE": "Other YouTube Features",
    "END_SCREEN": "End Screens",
}

_ISO_DURATION_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$")


def _parse_iso_duration_seconds(raw: str | None) -> int | None:
    if not raw:
        return None
    m = _ISO_DURATION_RE.match(raw.strip())
    if not m:
        return None
    h = int(m.group(1) or 0)
    mins = int(m.group(2) or 0)
    secs = int(m.group(3) or 0)
    return h * 3600 + mins * 60 + secs


class YouTubeAdapter(BaseSocialAdapter):
    """Official YouTube Data API v3 adapter for video uploads and channel management."""

    platform = SocialPlatform.YOUTUBE

    def _client_id(self) -> str:
        # Strictly separated from GOOGLE_CLIENT_ID (website login)
        return self.settings.YOUTUBE_CLIENT_ID

    def _client_secret(self) -> str:
        # Strictly separated from GOOGLE_CLIENT_SECRET (website login)
        return self.settings.YOUTUBE_CLIENT_SECRET

    def is_configured(self) -> bool:
        return bool(self._client_id() and self._client_secret())

    def get_authorization_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        code_challenge: str | None = None,
    ) -> str:
        self.ensure_configured()
        return build_google_auth_url(
            client_id=self._client_id(),
            redirect_uri=redirect_uri,
            scopes=[
                "https://www.googleapis.com/auth/youtube.upload",
                "https://www.googleapis.com/auth/youtube.readonly",
                "https://www.googleapis.com/auth/youtube.force-ssl",
                "https://www.googleapis.com/auth/yt-analytics.readonly",
            ],
            state=state,
            code_challenge=code_challenge,
        )

    async def exchange_authorization_code(
        self,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str | None = None,
    ) -> OAuthTokenBundle:
        self.ensure_configured()
        return await exchange_google_code(
            client_id=self._client_id(),
            client_secret=self._client_secret(),
            code=code,
            redirect_uri=redirect_uri,
            code_verifier=code_verifier,
        )

    async def refresh_access_token(self, refresh_token: str) -> OAuthTokenBundle:
        self.ensure_configured()
        return await refresh_google_token_async(
            client_id=self._client_id(),
            client_secret=self._client_secret(),
            refresh_token=refresh_token,
        )

    def refresh_access_token_sync(self, refresh_token: str) -> OAuthTokenBundle:
        self.ensure_configured()
        return refresh_google_token_sync(
            client_id=self._client_id(),
            client_secret=self._client_secret(),
            refresh_token=refresh_token,
        )

    async def fetch_account_profile(self, access_token: str) -> SocialProfileCandidate:
        channels = await self.fetch_available_accounts(access_token)
        if not channels:
            raise ExternalProviderException(
                message="No YouTube channel found for this Google account."
            )
        return channels[0]

    async def fetch_available_accounts(self, access_token: str) -> list[SocialProfileCandidate]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                "https://www.googleapis.com/youtube/v3/channels",
                params={"part": "snippet,statistics", "mine": "true"},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(message="Failed to fetch YouTube channels.")
            items = resp.json().get("items", [])

        candidates: list[SocialProfileCandidate] = []
        for ch in items:
            snippet = ch.get("snippet", {})
            thumbs = snippet.get("thumbnails", {})
            thumb_url = (thumbs.get("default") or thumbs.get("medium") or {}).get("url")
            candidates.append(
                SocialProfileCandidate(
                    platform_account_id=str(ch["id"]),
                    account_type=AccountType.YOUTUBE_CHANNEL,
                    username=str(snippet.get("customUrl") or snippet.get("title") or ch["id"]),
                    display_name=str(snippet.get("title") or ch["id"]),
                    profile_image_url=thumb_url,
                    metadata={"statistics": ch.get("statistics", {})},
                )
            )
        return candidates

    async def fetch_granted_scopes(self, access_token: str) -> list[str]:
        """Inspect actual Google OAuth granted scopes for this YouTube token."""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(
                    "https://oauth2.googleapis.com/tokeninfo",
                    params={"access_token": access_token},
                )
            if resp.status_code == 200:
                raw_scope = str((resp.json() or {}).get("scope") or "")
                return [s for s in raw_scope.split() if s]
        except Exception:
            return []
        return []

    async def validate_connection(
        self, access_token: str, account: dict[str, Any]
    ) -> tuple[bool, str | None]:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                "https://www.googleapis.com/youtube/v3/channels",
                params={"part": "id", "mine": "true"},
                headers={"Authorization": f"Bearer {access_token}"},
            )
        if resp.status_code == 200:
            return True, None
        return False, f"YouTube Data API returned status {resp.status_code}."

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
        title = (variant.get("title") or "").strip()
        if not title:
            errors.append("YouTube requires a video title.")
        elif len(title) > 100:
            errors.append(f"YouTube title exceeds 100 characters ({len(title)}/100).")
        tags = variant.get("tags") or []
        if sum(len(str(t)) for t in tags) > 500:
            errors.append("YouTube tags exceed 500 total characters.")
        if variant.get("made_for_kids") is None:
            errors.append(
                "YouTube requires an explicit audience selection: specify whether the video is made for kids (Yes or No)."
            )

        ctype = str(variant.get("content_type") or variant.get("post_format") or "video").lower().strip()
        if ctype in {"text", "post", "story"}:
            errors.append(
                f"YouTube only supports Video or Shorts uploads; '{ctype}' format has no official YouTube API."
            )
        videos = [m for m in media_items if m.get("media_type") == MediaType.VIDEO]
        if ctype == "shorts" and videos:
            vid = videos[0]
            dur = vid.get("duration_seconds")
            if isinstance(dur, (int, float)) and dur > 180.0:
                errors.append(
                    f"YouTube Shorts must be 3 minutes (180s) or shorter (currently {dur:.1f}s)."
                )
            elif isinstance(dur, (int, float)) and dur > 60.0:
                warnings.append(
                    "Shorts over 60 seconds require 16:9-free vertical/square framing to be classified as YouTube Shorts."
                )
            w, h = vid.get("width"), vid.get("height")
            if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0 and (w / h) > 1.02:
                errors.append(
                    f"YouTube Shorts require vertical (9:16) or square (1:1) video orientation (currently {w}x{h})."
                )
        return errors, warnings

    async def list_playlists(self, access_token: str) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                "https://www.googleapis.com/youtube/v3/playlists",
                params={"part": "snippet,status,contentDetails", "mine": "true", "maxResults": 50},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(
                    message="Failed to fetch YouTube channel playlists.",
                    details={"status": resp.status_code},
                )
            items = resp.json().get("items", [])
        return [
            {
                "id": str(item["id"]),
                "title": str((item.get("snippet") or {}).get("title") or item["id"]),
                "privacy_status": (item.get("status") or {}).get("privacyStatus") or "private",
                "item_count": int((item.get("contentDetails") or {}).get("itemCount") or 0),
            }
            for item in items
            if item.get("id")
        ]

    async def list_video_categories(
        self, access_token: str, *, region_code: str = "IN"
    ) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                "https://www.googleapis.com/youtube/v3/videoCategories",
                params={"part": "snippet", "regionCode": region_code},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if resp.status_code >= 400:
                return []
            items = resp.json().get("items", [])
        return [
            {"id": str(item["id"]), "title": str((item.get("snippet") or {}).get("title") or item["id"])}
            for item in items
            if (item.get("snippet") or {}).get("assignable", True) and item.get("id")
        ]

    def publish_post_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        snapshot: dict[str, Any],
        uploaded_media: list[dict[str, Any]],
        progress_callback: Callable[[int], None] | None = None,
    ) -> PublishOutcome:
        videos = [m for m in uploaded_media if m.get("media_type") == MediaType.VIDEO]
        if not videos:
            return PublishOutcome(
                success=False,
                error_code="UNSUPPORTED_OPERATION",
                error_message="YouTube Data API v3 only supports video uploads; text/image community posts are unsupported.",
                manual_share_data=self.build_manual_share_data(
                    snapshot=snapshot,
                    reason="YouTube Data API v3 does not expose an official Community image/text post endpoint.",
                ),
            )

        privacy = snapshot.get("privacy_status") or "private"
        if privacy not in ("private", "unlisted", "public"):
            privacy = "private"

        description = (snapshot.get("caption") or "").strip()
        hashtags = snapshot.get("hashtags") or []
        if hashtags:
            tag_str = " ".join(h if str(h).startswith("#") else f"#{h}" for h in hashtags)
            if tag_str not in description:
                description = f"{description}\n\n{tag_str}".strip()

        video = videos[0]
        snippet: dict[str, Any] = {
            "title": (snapshot.get("title") or "Untitled Video")[:100],
            "description": description[:5000],
            "tags": [str(t).strip() for t in (snapshot.get("tags") or []) if str(t).strip()][:30],
        }
        if snapshot.get("category_id"):
            snippet["categoryId"] = str(snapshot["category_id"])
        if snapshot.get("default_language"):
            snippet["defaultLanguage"] = str(snapshot["default_language"])

        status_block: dict[str, Any] = {"privacyStatus": privacy}
        if snapshot.get("made_for_kids") is not None:
            status_block["selfDeclaredMadeForKids"] = bool(snapshot["made_for_kids"])
        if snapshot.get("embeddable") is not None:
            status_block["embeddable"] = bool(snapshot["embeddable"])
        if snapshot.get("public_stats_viewable") is not None:
            status_block["publicStatsViewable"] = bool(snapshot["public_stats_viewable"])
        if snapshot.get("license") in ("youtube", "creativeCommon"):
            status_block["license"] = snapshot["license"]

        parts = ["snippet", "status"]
        metadata: dict[str, Any] = {"snippet": snippet, "status": status_block}
        if snapshot.get("recording_date"):
            rec_date = str(snapshot["recording_date"]).strip()
            if len(rec_date) == 10:
                rec_date = f"{rec_date}T00:00:00Z"
            metadata["recordingDetails"] = {"recordingDate": rec_date}
            parts.append("recordingDetails")

        try:
            with httpx.Client(timeout=180.0) as client:
                init_headers: dict[str, str] = {
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json; charset=UTF-8",
                    "X-Upload-Content-Type": video.get("mime_type", "video/mp4"),
                }
                if video.get("file_size_bytes"):
                    init_headers["X-Upload-Content-Length"] = str(int(video["file_size_bytes"]))
                init_resp = client.post(
                    "https://www.googleapis.com/upload/youtube/v3/videos",
                    params={"uploadType": "resumable", "part": ",".join(parts)},
                    headers=init_headers,
                    json=metadata,
                )
                if init_resp.status_code == 429 or init_resp.status_code >= 500:
                    return PublishOutcome(
                        success=False,
                        http_status=init_resp.status_code,
                        retryable=True,
                        retry_after_seconds=self._extract_retry_after(init_resp),
                        error_code="YOUTUBE_TRANSIENT_ERROR",
                        error_message="YouTube upload session initiation hit transient error.",
                    )
                if init_resp.status_code >= 400:
                    err_text = init_resp.text[:300]
                    err_code = "YOUTUBE_UPLOAD_INIT_REJECTED"
                    if "uploadLimitExceeded" in err_text or "quotaExceeded" in err_text:
                        err_code = "YOUTUBE_QUOTA_OR_AUDIT_RESTRICTED"
                    elif "youtubeSignupRequired" in err_text:
                        err_code = "YOUTUBE_CHANNEL_REQUIRED"
                    return PublishOutcome(
                        success=False,
                        http_status=init_resp.status_code,
                        retryable=False,
                        error_code=err_code,
                        error_message=err_text,
                    )

                upload_url = init_resp.headers.get("Location")
                if not upload_url:
                    return PublishOutcome(
                        success=False,
                        retryable=False,
                        error_code="YOUTUBE_MISSING_UPLOAD_URL",
                        error_message="YouTube did not return a resumable upload Location header.",
                    )

                # Chunked download + upload for videos > 4MB so real byte progress is emitted cleanly
                file_size = int(video.get("file_size_bytes") or 0)
                chunk_size = 4 * 1024 * 1024
                mime_type = video.get("mime_type", "video/mp4")
                if file_size > chunk_size:
                    up_resp = None
                    offset = 0
                    while offset < file_size:
                        end_byte = min(offset + chunk_size - 1, file_size - 1)
                        part_resp = client.get(
                            video["download_url"],
                            headers={"Range": f"bytes={offset}-{end_byte}"},
                        )
                        part_resp.raise_for_status()
                        chunk_bytes = part_resp.content
                        actual_end = offset + len(chunk_bytes) - 1
                        up_resp = client.put(
                            upload_url,
                            content=chunk_bytes,
                            headers={
                                "Content-Type": mime_type,
                                "Content-Length": str(len(chunk_bytes)),
                                "Content-Range": f"bytes {offset}-{actual_end}/{file_size}",
                            },
                        )
                        if progress_callback is not None and file_size > 0:
                            pct = min(99, max(1, round(((actual_end + 1) * 100) / file_size)))
                            progress_callback(pct)
                        if up_resp.status_code == 308:
                            offset += len(chunk_bytes)
                            continue
                        break
                    assert up_resp is not None
                else:
                    dl_resp = client.get(video["download_url"])
                    dl_resp.raise_for_status()
                    up_resp = client.put(
                        upload_url,
                        content=dl_resp.content,
                        headers={"Content-Type": mime_type},
                    )
                    if progress_callback is not None:
                        progress_callback(100)
        except (httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
            return PublishOutcome(
                success=False,
                ambiguous=True,
                error_code="PROVIDER_RESPONSE_LOST",
                error_message=f"YouTube upload timed out waiting for final response: {exc}",
            )
        except httpx.RequestError as exc:
            return PublishOutcome(
                success=False,
                retryable=True,
                error_code="NETWORK_ERROR",
                error_message=f"Network error contacting YouTube: {exc}",
            )

        if up_resp.status_code == 429 or up_resp.status_code >= 500:
            return PublishOutcome(
                success=False,
                http_status=up_resp.status_code,
                retryable=True,
                retry_after_seconds=self._extract_retry_after(up_resp),
                error_code="YOUTUBE_TRANSIENT_ERROR",
                error_message=f"YouTube upload transient error ({up_resp.status_code}).",
            )
        if up_resp.status_code >= 400:
            return PublishOutcome(
                success=False,
                http_status=up_resp.status_code,
                retryable=False,
                error_code="YOUTUBE_PUBLISH_REJECTED",
                error_message=up_resp.text[:300],
            )

        vid_id = str(up_resp.json().get("id", ""))
        extra: dict[str, Any] = {}
        if vid_id:
            cover_url = snapshot.get("cover_download_url")
            if cover_url:
                try:
                    with httpx.Client(timeout=30.0) as thumb_client:
                        img_dl = thumb_client.get(str(cover_url))
                        if img_dl.status_code == 200 and img_dl.content:
                            t_resp = thumb_client.post(
                                "https://www.googleapis.com/upload/youtube/v3/thumbnails/set",
                                params={"videoId": vid_id},
                                headers={
                                    "Authorization": f"Bearer {access_token}",
                                    "Content-Type": snapshot.get("cover_mime_type", "image/jpeg"),
                                },
                                content=img_dl.content,
                            )
                            extra["thumbnail_status"] = "uploaded" if t_resp.status_code < 400 else "failed"
                except Exception as exc:
                    extra["thumbnail_status"] = "failed"
                    extra["thumbnail_error"] = str(exc)[:200]

            playlist_id = (snapshot.get("playlist_id") or "").strip()
            if playlist_id:
                try:
                    with httpx.Client(timeout=15.0) as pl_client:
                        p_resp = pl_client.post(
                            "https://www.googleapis.com/youtube/v3/playlistItems",
                            params={"part": "snippet"},
                            headers={"Authorization": f"Bearer {access_token}"},
                            json={
                                "snippet": {
                                    "playlistId": playlist_id,
                                    "resourceId": {"kind": "youtube#video", "videoId": vid_id},
                                }
                            },
                        )
                        extra["playlist_status"] = "added" if p_resp.status_code < 400 else "failed"
                except Exception as exc:
                    extra["playlist_status"] = "failed"
                    extra["playlist_error"] = str(exc)[:200]

        verify_outcome = self.verify_publish_status_sync(
            access_token=access_token,
            account=account,
            snapshot=snapshot,
            external_post_id=vid_id,
        )
        verify_outcome.http_status = up_resp.status_code
        verify_outcome.upload_progress_pct = 100
        verify_outcome.extra = {**extra, **(verify_outcome.extra or {})}
        return verify_outcome

    def verify_publish_status_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        snapshot: dict[str, Any],
        external_post_id: str | None,
        creation_id: str | None = None,
    ) -> PublishOutcome:
        """Inspect YouTube uploadStatus, processingDetails, and privacyStatus without re-uploading."""
        vid_id = (external_post_id or "").strip()
        if not vid_id:
            return PublishOutcome(
                success=False,
                retryable=False,
                error_code="YOUTUBE_MISSING_VIDEO_ID",
                error_message="YouTube video ID is missing; cannot verify processing status.",
            )
        ctype = str((snapshot or {}).get("content_type") or "video").lower().strip()
        ext_url = (
            f"https://www.youtube.com/shorts/{vid_id}"
            if ctype == "shorts"
            else f"https://www.youtube.com/watch?v={vid_id}"
        )
        intended_privacy = str((snapshot or {}).get("privacy_status") or "private").lower().strip()
        if intended_privacy not in ("public", "private", "unlisted"):
            intended_privacy = "private"

        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.get(
                    "https://www.googleapis.com/youtube/v3/videos",
                    params={"part": "status,processingDetails", "id": vid_id},
                    headers={"Authorization": f"Bearer {access_token}"},
                )
        except httpx.RequestError:
            return PublishOutcome(
                success=True,
                processing_pending=True,
                retryable=True,
                external_post_id=vid_id,
                external_post_url=ext_url,
                provider_upload_status="uploaded",
                provider_processing_status="processing",
                upload_progress_pct=100,
                status_message="Video uploaded successfully. YouTube is processing your video.",
            )

        if resp.status_code == 429 or resp.status_code >= 500:
            return PublishOutcome(
                success=True,
                processing_pending=True,
                retryable=True,
                external_post_id=vid_id,
                external_post_url=ext_url,
                provider_upload_status="uploaded",
                provider_processing_status="processing",
                upload_progress_pct=100,
                status_message="Video uploaded successfully. YouTube is processing your video.",
            )
        if resp.status_code in (401, 403):
            return PublishOutcome(
                success=False,
                retryable=False,
                external_post_id=vid_id,
                error_code="YOUTUBE_PERMISSION_DENIED",
                error_message="YouTube authorization expired or missing while checking video status.",
            )

        raw_payload = resp.json() if hasattr(resp, "json") else {}
        items = raw_payload.get("items") if isinstance(raw_payload, dict) else None
        if not isinstance(items, list) or len(items) == 0:
            return PublishOutcome(
                success=True,
                processing_pending=True,
                external_post_id=vid_id,
                external_post_url=ext_url,
                provider_upload_status="uploaded",
                provider_processing_status="processing",
                provider_visibility_status=intended_privacy,
                upload_progress_pct=100,
                status_message="Video uploaded successfully. YouTube is processing your video.",
            )

        raw_item = items[0]
        item: dict[str, Any] = raw_item if isinstance(raw_item, dict) else {}
        st_raw = item.get("status")
        st: dict[str, Any] = st_raw if isinstance(st_raw, dict) else {}
        proc_raw = item.get("processingDetails")
        proc: dict[str, Any] = proc_raw if isinstance(proc_raw, dict) else {}
        upload_status = str(st.get("uploadStatus") or "").lower().strip()
        privacy_status = str(st.get("privacyStatus") or "").lower().strip()
        publish_at = st.get("publishAt")
        proc_status = str(proc.get("processingStatus") or "").lower().strip()

        if upload_status in ("failed", "rejected", "deleted") or proc_status in (
            "failed",
            "terminated",
        ):
            reason = (
                st.get("rejectionReason")
                or st.get("failureReason")
                or proc.get("processingFailureReason")
                or f"YouTube processing did not succeed ({upload_status or proc_status})."
            )
            return PublishOutcome(
                success=False,
                retryable=False,
                external_post_id=vid_id,
                external_post_url=ext_url,
                provider_upload_status=upload_status or None,
                provider_processing_status=proc_status or None,
                provider_visibility_status=privacy_status or None,
                upload_progress_pct=100,
                error_code=(
                    "YOUTUBE_UPLOAD_REJECTED"
                    if upload_status == "rejected"
                    else "YOUTUBE_PROCESSING_FAILED"
                ),
                error_message=str(reason)[:300],
            )

        is_processed = upload_status == "processed" and proc_status in ("", "succeeded")
        if is_processed:
            vis_label = (
                "scheduled"
                if (publish_at and privacy_status == "private")
                else (privacy_status or intended_privacy)
            )
            if intended_privacy == "public" and privacy_status != "public" and not publish_at:
                return PublishOutcome(
                    success=True,
                    processing_pending=True,
                    external_post_id=vid_id,
                    external_post_url=ext_url,
                    provider_upload_status=upload_status,
                    provider_processing_status=proc_status or "succeeded",
                    provider_visibility_status=privacy_status or None,
                    upload_progress_pct=100,
                    status_message="Video uploaded successfully. YouTube is finalizing public visibility.",
                )
            final_msg = (
                "Video published successfully on YouTube."
                if vis_label == "public"
                else f"Video processed and saved as {vis_label} on YouTube."
            )
            return PublishOutcome(
                success=True,
                processing_pending=False,
                external_post_id=vid_id,
                external_post_url=ext_url,
                provider_upload_status=upload_status,
                provider_processing_status=proc_status or "succeeded",
                provider_visibility_status=vis_label,
                upload_progress_pct=100,
                status_message=final_msg,
            )

        return PublishOutcome(
            success=True,
            processing_pending=True,
            external_post_id=vid_id,
            external_post_url=ext_url,
            provider_upload_status=upload_status or "uploaded",
            provider_processing_status=proc_status or "processing",
            provider_visibility_status=privacy_status or intended_privacy,
            upload_progress_pct=100,
            status_message="Video uploaded successfully. YouTube is processing your video.",
        )

    def fetch_post_status_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
    ) -> dict[str, Any]:
        try:
            with httpx.Client(timeout=12.0) as client:
                resp = client.get(
                    "https://www.googleapis.com/youtube/v3/videos",
                    params={"part": "status,snippet", "id": external_post_id},
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                if resp.status_code == 200:
                    items = resp.json().get("items") or []
                    if items:
                        return {
                            "supported": True,
                            "exists": True,
                            "state": "published",
                            "status": items[0].get("status"),
                        }
                    # Confirm token can still access user's channel before concluding deletion
                    ch_resp = client.get(
                        "https://www.googleapis.com/youtube/v3/channels",
                        params={"part": "id", "mine": "true"},
                        headers={"Authorization": f"Bearer {access_token}"},
                    )
                    if ch_resp.status_code == 200:
                        return {
                            "supported": True,
                            "exists": False,
                            "state": "deleted_externally",
                            "reason": "Video was not returned by YouTube Data API and appears deleted.",
                        }
                    if ch_resp.status_code == 401:
                        return {
                            "supported": True,
                            "exists": None,
                            "state": "account_disconnected",
                            "error_code": "YOUTUBE_TOKEN_EXPIRED",
                            "reason": "YouTube OAuth token expired. Reconnect channel.",
                        }
                    return {
                        "supported": True,
                        "exists": None,
                        "state": "permission_required",
                        "error_code": "YOUTUBE_PERMISSION_DENIED",
                        "reason": "YouTube channel access could not be verified.",
                    }
        except httpx.RequestError as exc:
            return {
                "supported": True,
                "exists": None,
                "state": "synchronization_failed",
                "error_code": "NETWORK_ERROR",
                "reason": f"Network error checking YouTube video status: {exc}",
            }

        if resp.status_code == 401:
            return {
                "supported": True,
                "exists": None,
                "state": "account_disconnected",
                "error_code": "YOUTUBE_TOKEN_EXPIRED",
                "reason": "YouTube OAuth token expired. Reconnect channel.",
            }
        if resp.status_code == 403:
            return {
                "supported": True,
                "exists": None,
                "state": "permission_required",
                "error_code": "YOUTUBE_PERMISSION_DENIED",
                "reason": "YouTube API permission required to inspect this video.",
            }
        return {
            "supported": True,
            "exists": None,
            "state": "synchronization_failed",
            "http_status": resp.status_code,
            "reason": f"YouTube Data API returned HTTP {resp.status_code}.",
        }

    def delete_post_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
        post_format: str | None = None,
    ) -> dict[str, Any]:
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.delete(
                    "https://www.googleapis.com/youtube/v3/videos",
                    params={"id": external_post_id},
                    headers={"Authorization": f"Bearer {access_token}"},
                )
        except httpx.RequestError as exc:
            return {
                "supported": True,
                "success": False,
                "error_code": "NETWORK_ERROR",
                "message": f"Network error contacting YouTube while deleting video: {exc}",
            }

        if resp.status_code in (200, 204):
            return {"supported": True, "success": True, "http_status": resp.status_code}
        if resp.status_code == 404:
            return {
                "supported": True,
                "success": False,
                "already_deleted": True,
                "error_code": "PUBLICATION_NOT_FOUND",
                "message": "YouTube video no longer exists or was already deleted.",
            }
        if resp.status_code == 401:
            return {
                "supported": True,
                "success": False,
                "error_code": "YOUTUBE_TOKEN_EXPIRED",
                "message": "YouTube OAuth token expired. Reconnect your channel before deleting.",
            }
        if resp.status_code == 403:
            return {
                "supported": True,
                "success": False,
                "error_code": "YOUTUBE_PERMISSION_DENIED",
                "permission_required": ["https://www.googleapis.com/auth/youtube.force-ssl"],
                "message": (
                    "YouTube deletion requires channel ownership and the youtube.force-ssl scope. "
                    "Reconnect your channel to grant deletion permission."
                ),
            }
        return {
            "supported": True,
            "success": False,
            "error_code": "YOUTUBE_DELETE_FAILED",
            "message": f"YouTube deletion failed ({resp.status_code}): {resp.text[:240]}",
        }

    @staticmethod
    def _parse_google_error(resp: httpx.Response) -> tuple[int, str]:
        try:
            err = (resp.json() or {}).get("error") or {}
            msg = str(err.get("message") or "") if isinstance(err, dict) else ""
        except Exception:
            msg = ""
        return resp.status_code, (msg or resp.text or f"HTTP {resp.status_code}")[:260]

    async def _yt_analytics_get(
        self,
        client: httpx.AsyncClient,
        *,
        params: dict[str, Any],
        headers: dict[str, str],
    ) -> httpx.Response:
        """Query YouTube Analytics API v2 with controlled backoff on transient 429/5xx errors."""
        resp: httpx.Response | None = None
        for attempt, wait_s in enumerate((0.4, 1.0)):
            resp = await client.get(
                "https://youtubeanalytics.googleapis.com/v2/reports",
                params=params,
                headers=headers,
            )
            if resp.status_code not in (429, 500, 502, 503):
                return resp
            if attempt == 0:
                await asyncio.sleep(wait_s)
        assert resp is not None
        return resp

    async def fetch_analytics(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
        post_format: str | None = None,
        published_at: datetime | None = None,
    ) -> AnalyticsOutcome:
        headers = {"Authorization": f"Bearer {access_token}"}
        expected_channel_id = str(account.get("platform_account_id") or "")
        age_hours: float | None = (
            max(0.0, (utc_now() - published_at).total_seconds() / 3600.0)
            if published_at is not None
            else None
        )

        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                v_resp = await client.get(
                    "https://www.googleapis.com/youtube/v3/videos",
                    params={
                        "part": "snippet,statistics,contentDetails,status",
                        "id": external_post_id,
                    },
                    headers=headers,
                )
                if v_resp.status_code == 401:
                    return AnalyticsOutcome(
                        supported=False,
                        error_code="YOUTUBE_TOKEN_EXPIRED",
                        unsupported_reason="YouTube OAuth token expired. Reconnect your channel.",
                        preserve_cached_on_failure=True,
                        data_source="youtube_data_api_v3",
                        provider_api_version="v3",
                    )
                if v_resp.status_code == 403:
                    return AnalyticsOutcome(
                        supported=False,
                        error_code="YOUTUBE_PERMISSION_DENIED",
                        permission_required=[
                            "https://www.googleapis.com/auth/youtube.readonly",
                            "https://www.googleapis.com/auth/yt-analytics.readonly",
                        ],
                        unsupported_reason="YouTube Data API permission denied. Reconnect your channel.",
                        preserve_cached_on_failure=True,
                        data_source="youtube_data_api_v3",
                        provider_api_version="v3",
                    )
                if v_resp.status_code == 429 or v_resp.status_code >= 500:
                    return AnalyticsOutcome(
                        supported=False,
                        error_code="YOUTUBE_TRANSIENT_ERROR",
                        unsupported_reason=f"Temporary YouTube API error ({v_resp.status_code}).",
                        temporary_failure=True,
                        preserve_cached_on_failure=True,
                        data_source="youtube_data_api_v3",
                        provider_api_version="v3",
                    )
                if v_resp.status_code >= 400:
                    return AnalyticsOutcome(
                        supported=False,
                        error_code="YOUTUBE_API_ERROR",
                        unsupported_reason=f"YouTube Data API returned {v_resp.status_code}.",
                        preserve_cached_on_failure=True,
                        data_source="youtube_data_api_v3",
                        provider_api_version="v3",
                    )

                items = v_resp.json().get("items") or []
                if not items:
                    ch_check = await client.get(
                        "https://www.googleapis.com/youtube/v3/channels",
                        params={"part": "id", "mine": "true"},
                        headers=headers,
                    )
                    if ch_check.status_code == 200:
                        return AnalyticsOutcome(
                            supported=False,
                            external_post_deleted=True,
                            error_code="PUBLICATION_DELETED_EXTERNALLY",
                            unsupported_reason="This YouTube video could not be found and appears to have been deleted on YouTube.",
                            preserve_cached_on_failure=True,
                            data_source="youtube_data_api_v3",
                            provider_api_version="v3",
                        )
                    return AnalyticsOutcome(
                        supported=False,
                        error_code="YOUTUBE_INACCESSIBLE",
                        unsupported_reason="YouTube video statistics unavailable.",
                        preserve_cached_on_failure=True,
                        data_source="youtube_data_api_v3",
                        provider_api_version="v3",
                    )

                video_item = items[0]
                snippet = video_item.get("snippet") or {}
                stats = video_item.get("statistics") or {}
                content_details = video_item.get("contentDetails") or {}
                v_status = video_item.get("status") or {}
                video_privacy = str(v_status.get("privacyStatus") or "").lower().strip()
                actual_channel_id = str(snippet.get("channelId") or "")
                if expected_channel_id and actual_channel_id and actual_channel_id != expected_channel_id:
                    return AnalyticsOutcome(
                        supported=False,
                        error_code="YOUTUBE_CHANNEL_MISMATCH",
                        permission_required=["https://www.googleapis.com/auth/yt-analytics.readonly"],
                        unsupported_reason=(
                            f"Stored video belongs to channel '{actual_channel_id}', not connected channel '{expected_channel_id}'."
                        ),
                        preserve_cached_on_failure=True,
                        data_source="youtube_data_api_v3",
                        provider_api_version="v3",
                    )

                dur_sec = _parse_iso_duration_seconds(content_details.get("duration"))
                is_shorts = (post_format or "").lower().strip() == "shorts" or (
                    isinstance(dur_sec, int) and dur_sec <= 180 and "#shorts" in str(snippet.get("description") or "").lower()
                )
                views: int | None = int(stats["viewCount"]) if "viewCount" in stats else None
                likes: int | None = int(stats["likeCount"]) if "likeCount" in stats else None
                comments: int | None = int(stats["commentCount"]) if "commentCount" in stats else None

                # YouTube Analytics API v2 uses Pacific Time (America/Los_Angeles) date boundaries
                pt_now = utc_now().astimezone(ZoneInfo("America/Los_Angeles"))
                end_date_obj = pt_now.date()
                pub_raw = str(snippet.get("publishedAt") or "")
                start_date_obj = end_date_obj - timedelta(days=30)
                if len(pub_raw) >= 10:
                    try:
                        pub_dt = datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
                        start_date_obj = pub_dt.astimezone(ZoneInfo("America/Los_Angeles")).date()
                    except ValueError:
                        try:
                            start_date_obj = datetime.strptime(pub_raw[:10], "%Y-%m-%d").date()
                        except ValueError:
                            pass
                elif published_at is not None:
                    start_date_obj = published_at.astimezone(ZoneInfo("America/Los_Angeles")).date()
                if start_date_obj > end_date_obj:
                    start_date_obj = end_date_obj
                start_date = start_date_obj.isoformat()
                end_date = end_date_obj.isoformat()

                owned_ch_id = actual_channel_id or expected_channel_id
                ids_candidates = (
                    [f"channel=={owned_ch_id}", "channel==MINE"]
                    if owned_ch_id
                    else ["channel==MINE"]
                )

                shares: int | None = None
                est_minutes_watched: float | None = None
                avg_view_duration_s: float | None = None
                avg_view_pct: float | None = None
                engaged_views: int | None = None
                subscribers_gained: int | None = None
                subscribers_lost: int | None = None
                top_sources: list[dict[str, Any]] = []
                daily_metrics: list[dict[str, Any]] = []
                demographics: dict[str, Any] | None = None
                yt_analytics_perm_missing = False
                yt_analytics_processing = False
                yt_analytics_temp_fail = False
                processing_note: str | None = None
                yt_analytics_reason: str | None = None
                effective_ids_param = ids_candidates[0]
                sum_resp: httpx.Response | None = None

                for idx_cand, cand_ids in enumerate(ids_candidates):
                    sum_resp = await self._yt_analytics_get(
                        client,
                        params={
                            "ids": cand_ids,
                            "startDate": start_date,
                            "endDate": end_date,
                            "filters": f"video=={external_post_id}",
                            "metrics": (
                                "views,likes,comments,shares,estimatedMinutesWatched,"
                                "averageViewDuration,averageViewPercentage,subscribersGained,subscribersLost"
                            ),
                        },
                        headers=headers,
                    )
                    effective_ids_param = cand_ids
                    if sum_resp.status_code == 200:
                        rows_check = (sum_resp.json() or {}).get("rows") or []
                        if rows_check or idx_cand == len(ids_candidates) - 1:
                            break
                        continue
                    if sum_resp.status_code in (400, 403) and idx_cand < len(ids_candidates) - 1:
                        continue
                    break

                assert sum_resp is not None
                collected_col_map: dict[str, Any] = {}
                summary_rows_present = False
                if sum_resp.status_code in (401, 403):
                    yt_analytics_perm_missing = True
                    _, raw_err = self._parse_google_error(sum_resp)
                    yt_analytics_reason = (
                        "YouTube Analytics scope (yt-analytics.readonly) is not granted or access was denied. "
                        f"Reconnect your YouTube channel to enable watch time, retention, shares, subscribers, traffic sources, and demographics. ({raw_err})"
                    )
                elif sum_resp.status_code in (429, 500, 502, 503):
                    yt_analytics_temp_fail = True
                    _, raw_err = self._parse_google_error(sum_resp)
                    yt_analytics_reason = f"Temporary YouTube Analytics API error ({sum_resp.status_code}): {raw_err}"
                elif sum_resp.status_code == 400:
                    _, err_400_msg = self._parse_google_error(sum_resp)
                    yt_analytics_reason = f"YouTube Analytics query fallback used ({err_400_msg})"
                    for metric_group in (
                        "views,estimatedMinutesWatched,averageViewDuration",
                        "averageViewPercentage",
                        "shares,subscribersGained,subscribersLost",
                        "likes,comments",
                    ):
                        g_resp = await self._yt_analytics_get(
                            client,
                            params={
                                "ids": effective_ids_param,
                                "startDate": start_date,
                                "endDate": end_date,
                                "filters": f"video=={external_post_id}",
                                "metrics": metric_group,
                            },
                            headers=headers,
                        )
                        if g_resp.status_code == 200:
                            g_json = g_resp.json()
                            g_cols = [c.get("name") for c in (g_json.get("columnHeaders") or [])]
                            g_rows = g_json.get("rows") or []
                            if g_rows:
                                summary_rows_present = True
                                row0 = g_rows[0]
                                for idx, cname in enumerate(g_cols):
                                    if cname and idx < len(row0):
                                        collected_col_map[cname] = row0[idx]
                        elif g_resp.status_code in (401, 403):
                            yt_analytics_perm_missing = True
                            break
                elif sum_resp.status_code == 200:
                    sum_json = sum_resp.json()
                    cols = [c.get("name") for c in (sum_json.get("columnHeaders") or [])]
                    rows = sum_json.get("rows") or []
                    if rows:
                        summary_rows_present = True
                        row = rows[0]
                        collected_col_map = {
                            cols[idx]: row[idx]
                            for idx in range(min(len(cols), len(row)))
                            if cols[idx]
                        }

                if collected_col_map:
                    if collected_col_map.get("views") is not None and views is None:
                        views = int(collected_col_map["views"])
                    if collected_col_map.get("likes") is not None and likes is None:
                        likes = int(collected_col_map["likes"])
                    if collected_col_map.get("comments") is not None and comments is None:
                        comments = int(collected_col_map["comments"])
                    if collected_col_map.get("shares") is not None:
                        shares = int(collected_col_map["shares"])
                    if collected_col_map.get("estimatedMinutesWatched") is not None:
                        est_minutes_watched = round(float(collected_col_map["estimatedMinutesWatched"]), 2)
                    if collected_col_map.get("averageViewDuration") is not None:
                        avg_view_duration_s = round(float(collected_col_map["averageViewDuration"]), 2)
                    if collected_col_map.get("averageViewPercentage") is not None:
                        avg_view_pct = round(float(collected_col_map["averageViewPercentage"]), 2)
                    if collected_col_map.get("subscribersGained") is not None:
                        subscribers_gained = int(collected_col_map["subscribersGained"])
                    if collected_col_map.get("subscribersLost") is not None:
                        subscribers_lost = int(collected_col_map["subscribersLost"])

                if not yt_analytics_perm_missing and not yt_analytics_temp_fail:
                    eng_v_resp = await self._yt_analytics_get(
                        client,
                        params={
                            "ids": effective_ids_param,
                            "startDate": start_date,
                            "endDate": end_date,
                            "filters": f"video=={external_post_id}",
                            "metrics": "engagedViews",
                        },
                        headers=headers,
                    )
                    if eng_v_resp.status_code == 200:
                        ev_rows = (eng_v_resp.json() or {}).get("rows") or []
                        if ev_rows and len(ev_rows[0]) >= 1 and ev_rows[0][0] is not None:
                            engaged_views = int(ev_rows[0][0])

                    if not summary_rows_present:
                        if age_hours is None or age_hours < 48.0:
                            yt_analytics_processing = True
                            processing_note = (
                                "YouTube Analytics typically experiences a 24-48 hour processing delay for new uploads; "
                                "watch time, shares, subscriber changes, and traffic sources will appear automatically once finalized."
                            )
                        elif video_privacy == "private":
                            yt_analytics_reason = (
                                "This video is Private and has not generated YouTube Analytics reporting rows yet."
                            )
                        elif views == 0:
                            yt_analytics_reason = (
                                "YouTube Analytics reported zero views/playback rows for this video in the selected date window."
                            )

                    daily_resp = await self._yt_analytics_get(
                        client,
                        params={
                            "ids": effective_ids_param,
                            "startDate": start_date,
                            "endDate": end_date,
                            "dimensions": "day",
                            "sort": "day",
                            "filters": f"video=={external_post_id}",
                            "metrics": "views,likes,comments,shares,estimatedMinutesWatched,averageViewDuration,subscribersGained,subscribersLost",
                        },
                        headers=headers,
                    )
                    if daily_resp.status_code == 400:
                        daily_resp = await self._yt_analytics_get(
                            client,
                            params={
                                "ids": effective_ids_param,
                                "startDate": start_date,
                                "endDate": end_date,
                                "dimensions": "day",
                                "sort": "day",
                                "filters": f"video=={external_post_id}",
                                "metrics": "views,estimatedMinutesWatched,averageViewDuration",
                            },
                            headers=headers,
                        )
                    if daily_resp.status_code == 200:
                        d_json = daily_resp.json()
                        d_cols = [c.get("name") for c in (d_json.get("columnHeaders") or [])]
                        for d_row in d_json.get("rows") or []:
                            dm = {d_cols[i]: d_row[i] for i in range(min(len(d_cols), len(d_row))) if d_cols[i]}
                            if dm.get("day"):
                                daily_metrics.append(dm)

                    ts_resp = await self._yt_analytics_get(
                        client,
                        params={
                            "ids": effective_ids_param,
                            "startDate": start_date,
                            "endDate": end_date,
                            "dimensions": "insightTrafficSourceType",
                            "sort": "-views",
                            "filters": f"video=={external_post_id}",
                            "metrics": "views,estimatedMinutesWatched",
                        },
                        headers=headers,
                    )
                    if ts_resp.status_code == 200:
                        ts_rows = ts_resp.json().get("rows") or []
                        total_ts_views = sum(int(r[1] or 0) for r in ts_rows if len(r) >= 2)
                        for r in ts_rows[:8]:
                            if len(r) < 2:
                                continue
                            raw_src = str(r[0])
                            src_views = int(r[1] or 0)
                            pct = round((src_views / total_ts_views) * 100.0, 1) if total_ts_views > 0 else 0.0
                            top_sources.append(
                                {
                                    "label": _YT_TRAFFIC_LABELS.get(raw_src, raw_src.replace("_", " ").title()),
                                    "value": src_views,
                                    "pct": pct,
                                }
                            )

                    demo_scope = "video"
                    demo_resp = await self._yt_analytics_get(
                        client,
                        params={
                            "ids": effective_ids_param,
                            "startDate": start_date,
                            "endDate": end_date,
                            "dimensions": "ageGroup,gender",
                            "filters": f"video=={external_post_id}",
                            "metrics": "viewerPercentage",
                        },
                        headers=headers,
                    )
                    demo_rows = demo_resp.json().get("rows") or [] if demo_resp.status_code == 200 else []
                    if not demo_rows:
                        demo_scope = "channel"
                        ch_start = (end_date_obj - timedelta(days=90)).isoformat()
                        demo_resp = await self._yt_analytics_get(
                            client,
                            params={
                                "ids": effective_ids_param,
                                "startDate": ch_start,
                                "endDate": end_date,
                                "dimensions": "ageGroup,gender",
                                "metrics": "viewerPercentage",
                            },
                            headers=headers,
                        )
                        demo_rows = demo_resp.json().get("rows") or [] if demo_resp.status_code == 200 else []

                    if demo_rows:
                        age_totals: dict[str, float] = {}
                        gender_totals: dict[str, float] = {}
                        for dr in demo_rows:
                            if len(dr) < 3:
                                continue
                            age_lbl = str(dr[0]).replace("age", "")
                            gen_lbl = str(dr[1]).replace("_", " ").title()
                            pct_val = float(dr[2] or 0.0)
                            age_totals[age_lbl] = age_totals.get(age_lbl, 0.0) + pct_val
                            gender_totals[gen_lbl] = gender_totals.get(gen_lbl, 0.0) + pct_val
                        demographics = {
                            "account_level": demo_scope == "channel",
                            "disclaimer": (
                                "Video-level viewer demographics reported by YouTube Analytics API."
                                if demo_scope == "video"
                                else "Channel audience demographics (last 90 days) — YouTube hides video-level demographics until privacy sample thresholds are met."
                            ),
                            "eligible": True,
                            "status": "available",
                            "metric_source": "youtube_analytics_api_v2",
                            "age": [
                                {"label": k, "value": round(v * 10), "pct": round(v, 1)}
                                for k, v in sorted(age_totals.items())
                            ],
                            "gender": [
                                {"label": k, "value": round(v * 10), "pct": round(v, 1)}
                                for k, v in sorted(gender_totals.items(), key=lambda x: -x[1])
                            ],
                            "country": [],
                            "city": [],
                        }
                    else:
                        demographics = {
                            "account_level": True,
                            "eligible": False,
                            "status": "processing" if yt_analytics_processing else "unavailable",
                            "reason": (
                                processing_note
                                or yt_analytics_reason
                                or "YouTube requires sufficient logged-in viewer volume before releasing demographic breakdowns."
                            ),
                        }
                elif yt_analytics_perm_missing:
                    demographics = {
                        "account_level": True,
                        "eligible": False,
                        "status": "permission_required",
                        "reason": yt_analytics_reason,
                    }
        except httpx.RequestError as exc:
            return AnalyticsOutcome(
                supported=False,
                error_code="NETWORK_ERROR",
                unsupported_reason=f"Network error contacting YouTube APIs: {exc}",
                temporary_failure=True,
                preserve_cached_on_failure=True,
                data_source="youtube_api",
                provider_api_version="v3/v2",
            )

        eng_pairs = [("likes", likes), ("comments", comments), ("shares", shares)]
        included = [k for k, v in eng_pairs if isinstance(v, int)]
        missing_eng = [k for k, v in eng_pairs if not isinstance(v, int)]
        engagement = sum(v for _, v in eng_pairs if isinstance(v, int)) if included else None
        is_partial = bool(included and missing_eng)

        total_watch_ms = (
            round(est_minutes_watched * 60_000)
            if isinstance(est_minutes_watched, (int, float))
            else None
        )
        avg_watch_ms = (
            round(avg_view_duration_s * 1000)
            if isinstance(avg_view_duration_s, (int, float))
            else None
        )

        def _yt_metric_state(val: Any, source: str, *, is_analytics_api: bool = False) -> dict[str, Any]:
            if val is not None:
                return {"status": "available", "source_metric": source}
            if is_analytics_api and yt_analytics_perm_missing:
                return {
                    "status": "permission_required",
                    "reason": yt_analytics_reason,
                    "source_metric": source,
                }
            if is_analytics_api and yt_analytics_temp_fail:
                return {
                    "status": "temporarily_failed",
                    "reason": yt_analytics_reason,
                    "source_metric": source,
                }
            if is_analytics_api and yt_analytics_processing:
                return {
                    "status": "processing",
                    "reason": processing_note,
                    "source_metric": source,
                }
            return {
                "status": "unavailable",
                "reason": yt_analytics_reason or "Metric was not returned by YouTube for this video yet.",
                "source_metric": source,
            }

        availability: dict[str, dict[str, Any]] = {
            "views": _yt_metric_state(views, "viewCount"),
            "likes": _yt_metric_state(likes, "likeCount"),
            "comments": _yt_metric_state(comments, "commentCount"),
            "shares": _yt_metric_state(shares, "shares", is_analytics_api=True),
            "engaged_views": _yt_metric_state(engaged_views, "engagedViews", is_analytics_api=True),
            "estimated_minutes_watched": _yt_metric_state(
                est_minutes_watched, "estimatedMinutesWatched", is_analytics_api=True
            ),
            "average_view_duration_seconds": _yt_metric_state(
                avg_view_duration_s, "averageViewDuration", is_analytics_api=True
            ),
            "average_view_percentage": _yt_metric_state(
                avg_view_pct, "averageViewPercentage", is_analytics_api=True
            ),
            "subscribers_gained": _yt_metric_state(
                subscribers_gained, "subscribersGained", is_analytics_api=True
            ),
            "subscribers_lost": _yt_metric_state(
                subscribers_lost, "subscribersLost", is_analytics_api=True
            ),
            "top_sources": (
                {"status": "available", "source_metric": "insightTrafficSourceType"}
                if top_sources
                else _yt_metric_state(None, "insightTrafficSourceType", is_analytics_api=True)
            ),
            "saves": {
                "status": "unsupported",
                "reason": "Saves metric is not exposed by YouTube APIs.",
            },
            "profile_visits": {
                "status": "unsupported",
                "reason": "Profile visits is Instagram-specific and not applicable to YouTube.",
            },
            "reach": {
                "status": "unsupported",
                "reason": "Unique viewer reach is not returned on this YouTube video report.",
            },
        }

        ext_url = (
            f"https://www.youtube.com/shorts/{external_post_id}"
            if is_shorts
            else f"https://www.youtube.com/watch?v={external_post_id}"
        )

        return AnalyticsOutcome(
            supported=True,
            views=views,
            likes=likes,
            comments=comments,
            shares=shares,
            engagement=engagement,
            total_interactions=engagement,
            interactions_is_calculated=is_partial,
            interactions_included_metrics=included,
            avg_watch_time_ms=avg_watch_ms,
            total_watch_time_ms=total_watch_ms,
            estimated_minutes_watched=est_minutes_watched,
            average_view_duration_seconds=avg_view_duration_s,
            average_view_percentage=avg_view_pct,
            engaged_views=engaged_views,
            subscribers_gained=subscribers_gained,
            subscribers_lost=subscribers_lost,
            top_sources_of_views=top_sources,
            daily_metrics=daily_metrics,
            audience_demographics=demographics,
            processing_delay_note=processing_note,
            unsupported_reason=yt_analytics_reason if yt_analytics_perm_missing else None,
            metric_availability=availability,
            provider_media={
                "permalink": ext_url,
                "is_shorts": is_shorts,
                "duration_seconds": dur_sec,
                "privacy_status": video_privacy or None,
                "thumbnail_url": (
                    ((snippet.get("thumbnails") or {}).get("high") or (snippet.get("thumbnails") or {}).get("default") or {}).get("url")
                ),
            },
            permission_required=(
                ["https://www.googleapis.com/auth/yt-analytics.readonly"]
                if yt_analytics_perm_missing
                else []
            ),
            data_source=(
                "youtube_data_api_v3"
                if yt_analytics_perm_missing
                else "youtube_data_v3_and_analytics_v2"
            ),
            provider_api_version="v3/v2",
        )
