from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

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
from app.utils.time import utc_now


class XAdapter(BaseSocialAdapter):
    """Official X (Twitter) API v2 adapter using OAuth 2.0 Authorization Code with PKCE."""

    platform = SocialPlatform.X

    def is_configured(self) -> bool:
        return bool(self.settings.X_CLIENT_ID and self.settings.X_CLIENT_SECRET)

    def get_authorization_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        code_challenge: str | None = None,
    ) -> str:
        self.ensure_configured()
        params: dict[str, str] = {
            "response_type": "code",
            "client_id": self.settings.X_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "scope": "tweet.read tweet.write users.read media.write offline.access",
            "state": state,
        }
        if code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"
        return f"https://x.com/i/oauth2/authorize?{urlencode(params)}"

    async def exchange_authorization_code(
        self,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str | None = None,
    ) -> OAuthTokenBundle:
        self.ensure_configured()
        data: dict[str, str] = {
            "code": code,
            "grant_type": "authorization_code",
            "client_id": self.settings.X_CLIENT_ID,
            "redirect_uri": redirect_uri,
        }
        if code_verifier:
            data["code_verifier"] = code_verifier

        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://api.x.com/2/oauth2/token",
                data=data,
                auth=(self.settings.X_CLIENT_ID, self.settings.X_CLIENT_SECRET),
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(
                    message="X OAuth token exchange failed.",
                    details={"status": resp.status_code},
                )
            payload = resp.json()

        expires_in = int(payload.get("expires_in", 7200))
        return OAuthTokenBundle(
            access_token=payload["access_token"],
            refresh_token=payload.get("refresh_token"),
            expires_at=utc_now() + timedelta(seconds=expires_in),
            scopes=str(payload.get("scope", "")).split(),
            raw=payload,
        )

    async def refresh_access_token(self, refresh_token: str) -> OAuthTokenBundle:
        self.ensure_configured()
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://api.x.com/2/oauth2/token",
                data={"refresh_token": refresh_token, "grant_type": "refresh_token"},
                auth=(self.settings.X_CLIENT_ID, self.settings.X_CLIENT_SECRET),
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(message="X token refresh failed.")
            payload = resp.json()
        return OAuthTokenBundle(
            access_token=payload["access_token"],
            refresh_token=payload.get("refresh_token") or refresh_token,
            expires_at=utc_now() + timedelta(seconds=int(payload.get("expires_in", 7200))),
            raw=payload,
        )

    def refresh_access_token_sync(self, refresh_token: str) -> OAuthTokenBundle:
        self.ensure_configured()
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(
                "https://api.x.com/2/oauth2/token",
                data={"refresh_token": refresh_token, "grant_type": "refresh_token"},
                auth=(self.settings.X_CLIENT_ID, self.settings.X_CLIENT_SECRET),
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(message="X token refresh failed.")
            payload = resp.json()
        return OAuthTokenBundle(
            access_token=payload["access_token"],
            refresh_token=payload.get("refresh_token") or refresh_token,
            expires_at=utc_now() + timedelta(seconds=int(payload.get("expires_in", 7200))),
            raw=payload,
        )

    async def fetch_account_profile(self, access_token: str) -> SocialProfileCandidate:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                "https://api.x.com/2/users/me",
                params={"user.fields": "id,name,username,profile_image_url"},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(message="Failed to fetch X user profile.")
            data = resp.json().get("data", {})
        return SocialProfileCandidate(
            platform_account_id=str(data["id"]),
            account_type=AccountType.X_USER,
            username=str(data.get("username") or data["id"]),
            display_name=str(data.get("name") or data.get("username") or data["id"]),
            profile_image_url=data.get("profile_image_url"),
        )

    async def fetch_available_accounts(self, access_token: str) -> list[SocialProfileCandidate]:
        return [await self.fetch_account_profile(access_token)]

    async def validate_connection(
        self, access_token: str, account: dict[str, Any]
    ) -> tuple[bool, str | None]:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                "https://api.x.com/2/users/me",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        if resp.status_code == 200:
            return True, None
        return False, f"X API returned status {resp.status_code}."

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
        ctype = str(variant.get("content_type") or "").lower().strip()
        if ctype == "story":
            errors.append("Story format is not supported by the official X API.")
        max_len = int(
            (account.get("metadata") or {}).get("max_text_length")
            or (account.get("capabilities") or {}).get("max_text_length")
            or self.capabilities.max_text_length
        )
        caption = (variant.get("caption") or "").strip()
        hashtags = variant.get("hashtags") or []
        combined = caption
        if hashtags:
            tag_str = " ".join(h if str(h).startswith("#") else f"#{h}" for h in hashtags)
            if tag_str not in combined:
                combined = f"{combined} {tag_str}".strip()
        if not combined and not media_items:
            errors.append("X posts require text or at least one media attachment.")
        if len(combined) > max_len:
            errors.append(
                f"Post text exceeds X limit ({len(combined)}/{max_len} characters)."
            )

        images = [m for m in media_items if m.get("media_type") == MediaType.IMAGE]
        videos = [m for m in media_items if m.get("media_type") == MediaType.VIDEO]
        if images and videos:
            errors.append("X posts cannot mix images and videos in a single tweet.")
        for img in images:
            sz = img.get("file_size_bytes") or 0
            if isinstance(sz, (int, float)) and sz > 5 * 1024 * 1024:
                errors.append(
                    f"Image '{img.get('filename', '')}' exceeds X's 5 MB image upload limit."
                )
        for vid in videos:
            dur = vid.get("duration_seconds")
            if isinstance(dur, (int, float)) and dur > 140.0:
                errors.append(
                    f"Video '{vid.get('filename', '')}' exceeds X's 140-second standard video limit ({dur:.1f}s)."
                )
        return errors, warnings

    def upload_media_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        media_items: list[dict[str, Any]],
        progress_callback: Any = None,
    ) -> list[dict[str, Any]]:
        if not media_items:
            return []
        import time

        uploaded: list[dict[str, Any]] = []
        with httpx.Client(timeout=90.0) as client:
            for item in media_items:
                if not item.get("download_url"):
                    continue
                dl_resp = client.get(item["download_url"])
                dl_resp.raise_for_status()
                raw_bytes = dl_resp.content
                is_video = item.get("media_type") == MediaType.VIDEO
                mime_type = item.get("mime_type") or (
                    "video/mp4" if is_video else "image/jpeg"
                )
                media_category = "tweet_video" if is_video else "tweet_image"

                if is_video or len(raw_bytes) > 4 * 1024 * 1024:
                    init_resp = client.post(
                        "https://api.x.com/2/media/upload/initialize",
                        headers={
                            "Authorization": f"Bearer {access_token}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "total_bytes": len(raw_bytes),
                            "media_type": mime_type,
                            "media_category": media_category,
                        },
                    )
                    if init_resp.status_code >= 400:
                        raise ExternalProviderException(
                            message="X chunked media upload initialization failed.",
                            details={"status": init_resp.status_code},
                        )
                    media_id = str(
                        init_resp.json().get("data", {}).get("id")
                        or init_resp.json().get("media_id_string")
                        or ""
                    )
                    chunk_size = 2 * 1024 * 1024
                    for idx, offset in enumerate(range(0, max(1, len(raw_bytes)), chunk_size)):
                        chunk = raw_bytes[offset : offset + chunk_size]
                        app_resp = client.post(
                            f"https://api.x.com/2/media/upload/{media_id}/append",
                            headers={"Authorization": f"Bearer {access_token}"},
                            files={"media": (item.get("filename", "chunk"), chunk, mime_type)},
                            data={"segment_index": str(idx)},
                        )
                        if app_resp.status_code >= 400:
                            raise ExternalProviderException(
                                message="X media chunk append failed.",
                                details={"status": app_resp.status_code},
                            )
                        if progress_callback is not None and len(raw_bytes) > 0:
                            pct = min(99, max(1, round(((offset + len(chunk)) * 100) / len(raw_bytes))))
                            progress_callback(pct)
                    fin_resp = client.post(
                        f"https://api.x.com/2/media/upload/{media_id}/finalize",
                        headers={"Authorization": f"Bearer {access_token}"},
                    )
                    if fin_resp.status_code >= 400:
                        raise ExternalProviderException(
                            message="X media upload finalize failed.",
                            details={"status": fin_resp.status_code},
                        )
                    proc_info = fin_resp.json().get("data", {}).get("processing_info") or fin_resp.json().get("processing_info")
                    polls = 0
                    while proc_info and proc_info.get("state") in ("pending", "in_progress") and polls < 10:
                        wait_s = min(int(proc_info.get("check_after_secs") or 2), 5)
                        time.sleep(wait_s)
                        polls += 1
                        st_resp = client.get(
                            "https://api.x.com/2/media/upload",
                            params={"command": "STATUS", "media_id": media_id},
                            headers={"Authorization": f"Bearer {access_token}"},
                        )
                        if st_resp.status_code >= 400:
                            break
                        proc_info = st_resp.json().get("data", {}).get("processing_info") or st_resp.json().get("processing_info")
                    if proc_info and proc_info.get("state") == "failed":
                        raise ExternalProviderException(
                            message="X rejected video during media processing.",
                            details={"processing_info": proc_info},
                        )
                else:
                    up_resp = client.post(
                        "https://api.x.com/2/media/upload",
                        headers={"Authorization": f"Bearer {access_token}"},
                        files={
                            "media": (
                                item.get("filename", "media"),
                                raw_bytes,
                                mime_type,
                            )
                        },
                        data={"media_category": media_category},
                    )
                    if up_resp.status_code >= 400:
                        raise ExternalProviderException(
                            message="X media upload failed.",
                            details={"status": up_resp.status_code},
                        )
                    media_id = str(
                        up_resp.json().get("data", {}).get("id")
                        or up_resp.json().get("media_id_string")
                        or ""
                    )

                uploaded.append({**item, "x_media_id": str(media_id)})
        return uploaded

    def publish_post_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        snapshot: dict[str, Any],
        uploaded_media: list[dict[str, Any]],
    ) -> PublishOutcome:
        text = (snapshot.get("caption") or "").strip()
        hashtags = snapshot.get("hashtags") or []
        if hashtags:
            tag_str = " ".join(h if str(h).startswith("#") else f"#{h}" for h in hashtags)
            if tag_str not in text:
                text = f"{text} {tag_str}".strip()

        body: dict[str, Any] = {"text": text}
        reply_settings = snapshot.get("reply_settings")
        if reply_settings in ("everyone", "mentionedUsers", "following", "subscribers", "verified") and reply_settings != "everyone":
            body["reply_settings"] = reply_settings
        media_ids = [m["x_media_id"] for m in uploaded_media if m.get("x_media_id")]
        if media_ids:
            body["media"] = {"media_ids": media_ids}
            media_alt_texts = snapshot.get("media_alt_texts") or {}
            single_alt = snapshot.get("alt_text")
            with httpx.Client(timeout=10.0) as meta_client:
                for m in uploaded_media:
                    x_mid = m.get("x_media_id")
                    if not x_mid or m.get("media_type") != MediaType.IMAGE:
                        continue
                    alt_val = media_alt_texts.get(str(m.get("id"))) or (
                        single_alt if len(uploaded_media) == 1 else None
                    )
                    if alt_val:
                        try:
                            meta_client.post(
                                "https://api.x.com/2/media/metadata",
                                headers={
                                    "Authorization": f"Bearer {access_token}",
                                    "Content-Type": "application/json",
                                },
                                json={"id": x_mid, "metadata": {"alt_text": {"text": str(alt_val)[:1000]}}},
                            )
                        except httpx.RequestError:
                            pass

        try:
            with httpx.Client(timeout=20.0) as client:
                resp = client.post(
                    "https://api.x.com/2/tweets",
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Content-Type": "application/json",
                    },
                    json=body,
                )
        except (httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
            return PublishOutcome(
                success=False,
                ambiguous=True,
                error_code="PROVIDER_RESPONSE_LOST",
                error_message=f"X publish timed out: {exc}",
            )
        except httpx.RequestError as exc:
            return PublishOutcome(
                success=False,
                retryable=True,
                error_code="NETWORK_ERROR",
                error_message=f"Network error contacting X: {exc}",
            )

        if resp.status_code == 429 or resp.status_code >= 500:
            retry_after = self._extract_retry_after(resp)
            return PublishOutcome(
                success=False,
                http_status=resp.status_code,
                retryable=True,
                retry_after_seconds=retry_after,
                error_code="X_RATE_LIMITED" if resp.status_code == 429 else "X_TRANSIENT_ERROR",
                error_message=f"X API rate limit or transient error ({resp.status_code}).",
            )
        if resp.status_code >= 400:
            body_text = resp.text[:300]
            lower_text = body_text.lower()
            if resp.status_code == 402 or "credit" in lower_text or "billing" in lower_text:
                err_code = "X_BILLING_OR_CREDITS_REQUIRED"
            elif resp.status_code == 403:
                err_code = "X_INSUFFICIENT_PERMISSIONS"
            elif resp.status_code == 401:
                err_code = "X_TOKEN_INVALID"
            else:
                err_code = "X_PUBLISH_REJECTED"
            return PublishOutcome(
                success=False,
                http_status=resp.status_code,
                retryable=False,
                error_code=err_code,
                error_message=body_text,
            )

        tweet_id = str(resp.json().get("data", {}).get("id", ""))
        username = account.get("username", "i")
        return PublishOutcome(
            success=True,
            external_post_id=tweet_id,
            external_post_url=f"https://x.com/{username}/status/{tweet_id}" if tweet_id else None,
            http_status=resp.status_code,
            provider_request_id=resp.headers.get("x-transaction-id"),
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
                    f"https://api.x.com/2/tweets/{external_post_id}",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
        except httpx.RequestError as exc:
            return {
                "supported": True,
                "exists": None,
                "state": "synchronization_failed",
                "error_code": "NETWORK_ERROR",
                "reason": f"Network error verifying X post: {exc}",
            }

        if resp.status_code == 200:
            payload = resp.json() if resp.content else {}
            if payload.get("data"):
                return {"supported": True, "exists": True, "state": "published"}
            errors = payload.get("errors") or []
            err_blob = " ".join(str(e.get("type") or "") + " " + str(e.get("detail") or "") for e in errors).lower()
            if "not-found" in err_blob or "deleted" in err_blob or "could not find tweet" in err_blob:
                return {
                    "supported": True,
                    "exists": False,
                    "state": "deleted_externally",
                    "reason": "Post was not found on X and appears deleted.",
                }
            return {
                "supported": True,
                "exists": None,
                "state": "publication_inaccessible",
                "reason": "X returned an error without post payload.",
            }
        if resp.status_code == 404:
            return {
                "supported": True,
                "exists": False,
                "state": "deleted_externally",
                "reason": "Post returned 404 on X.",
            }
        if resp.status_code == 401:
            return {
                "supported": True,
                "exists": None,
                "state": "account_disconnected",
                "error_code": "X_TOKEN_EXPIRED",
                "reason": "X OAuth token expired. Reconnect your account.",
            }
        if resp.status_code == 403:
            return {
                "supported": True,
                "exists": None,
                "state": "permission_required",
                "error_code": "X_PERMISSION_DENIED",
                "reason": "X API permission or developer tier access missing.",
            }
        return {
            "supported": True,
            "exists": None,
            "state": "synchronization_failed",
            "http_status": resp.status_code,
            "reason": f"X API returned HTTP {resp.status_code}.",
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
                    f"https://api.x.com/2/tweets/{external_post_id}",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
        except httpx.RequestError as exc:
            return {
                "supported": True,
                "success": False,
                "error_code": "NETWORK_ERROR",
                "message": f"Network error contacting X while deleting post: {exc}",
            }

        if resp.status_code == 200:
            deleted = bool((resp.json() or {}).get("data", {}).get("deleted", True))
            return {"supported": True, "success": deleted, "http_status": 200}
        if resp.status_code == 204:
            return {"supported": True, "success": True, "http_status": 204}
        if resp.status_code == 404:
            return {
                "supported": True,
                "success": False,
                "already_deleted": True,
                "error_code": "PUBLICATION_NOT_FOUND",
                "message": "X post no longer exists or was already deleted.",
            }
        if resp.status_code == 401:
            return {
                "supported": True,
                "success": False,
                "error_code": "X_TOKEN_EXPIRED",
                "message": "X OAuth token expired. Reconnect your account before deleting.",
            }
        if resp.status_code == 403:
            return {
                "supported": True,
                "success": False,
                "error_code": "X_PERMISSION_DENIED",
                "permission_required": ["tweet.write"],
                "message": "X deletion denied (missing tweet.write permission or account ownership).",
            }
        return {
            "supported": True,
            "success": False,
            "error_code": "X_DELETE_FAILED",
            "message": f"X deletion failed ({resp.status_code}): {resp.text[:240]}",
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
        headers = {"Authorization": f"Bearer {access_token}"}
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(
                    f"https://api.x.com/2/tweets/{external_post_id}",
                    params={"tweet.fields": "public_metrics,non_public_metrics"},
                    headers=headers,
                )
                if resp.status_code in (400, 403):
                    resp = await client.get(
                        f"https://api.x.com/2/tweets/{external_post_id}",
                        params={"tweet.fields": "public_metrics"},
                        headers=headers,
                    )
        except httpx.RequestError as exc:
            return AnalyticsOutcome(
                supported=False,
                error_code="NETWORK_ERROR",
                unsupported_reason=f"Network error contacting X API: {exc}",
                temporary_failure=True,
                preserve_cached_on_failure=True,
                data_source="x_api_v2",
                provider_api_version="v2",
            )

        if resp.status_code == 401:
            return AnalyticsOutcome(
                supported=False,
                error_code="X_TOKEN_EXPIRED",
                unsupported_reason="X access token expired. Reconnect your account.",
                preserve_cached_on_failure=True,
                data_source="x_api_v2",
                provider_api_version="v2",
            )
        if resp.status_code == 403:
            return AnalyticsOutcome(
                supported=False,
                error_code="X_PERMISSION_REQUIRED",
                permission_required=["tweet.read"],
                unsupported_reason="X post metrics inaccessible on current API tier or permission.",
                preserve_cached_on_failure=True,
                data_source="x_api_v2",
                provider_api_version="v2",
            )
        if resp.status_code == 404:
            return AnalyticsOutcome(
                supported=False,
                external_post_deleted=True,
                error_code="PUBLICATION_DELETED_EXTERNALLY",
                unsupported_reason="X post was not found and appears to have been deleted externally.",
                preserve_cached_on_failure=True,
                data_source="x_api_v2",
                provider_api_version="v2",
            )
        if resp.status_code == 429 or resp.status_code >= 500:
            return AnalyticsOutcome(
                supported=False,
                error_code="X_TRANSIENT_ERROR",
                unsupported_reason=f"Temporary X API error ({resp.status_code}).",
                temporary_failure=True,
                preserve_cached_on_failure=True,
                data_source="x_api_v2",
                provider_api_version="v2",
            )
        if resp.status_code >= 400:
            return AnalyticsOutcome(
                supported=False,
                unsupported_reason="X post metrics inaccessible on current API tier.",
                preserve_cached_on_failure=True,
                data_source="x_api_v2",
                provider_api_version="v2",
            )

        payload = resp.json() if resp.content else {}
        data = payload.get("data") or {}
        if not data:
            errs = payload.get("errors") or []
            err_blob = " ".join(str(e.get("type") or "") + " " + str(e.get("detail") or "") for e in errs).lower()
            if "not-found" in err_blob or "deleted" in err_blob:
                return AnalyticsOutcome(
                    supported=False,
                    external_post_deleted=True,
                    error_code="PUBLICATION_DELETED_EXTERNALLY",
                    unsupported_reason="X post was not found and appears deleted externally.",
                    preserve_cached_on_failure=True,
                    data_source="x_api_v2",
                    provider_api_version="v2",
                )
        metrics = data.get("public_metrics") or {}
        non_pub = data.get("non_public_metrics") or {}

        likes = metrics.get("like_count")
        comments = metrics.get("reply_count")
        shares = metrics.get("retweet_count")
        reposts = metrics.get("quote_count")
        saves = metrics.get("bookmark_count")
        impressions = metrics.get("impression_count") or non_pub.get("impression_count")
        clicks = non_pub.get("url_link_clicks") or non_pub.get("user_profile_clicks")
        eng_pairs = [
            ("likes", likes),
            ("comments", comments),
            ("shares", shares),
            ("reposts", reposts),
            ("saves", saves),
        ]
        included = [k for k, v in eng_pairs if isinstance(v, int)]
        missing_eng = [k for k, v in eng_pairs if not isinstance(v, int)]
        engagement = sum(v for _, v in eng_pairs if isinstance(v, int)) if included else None
        return AnalyticsOutcome(
            supported=True,
            likes=likes,
            comments=comments,
            shares=shares,
            reposts=reposts,
            saves=saves,
            impressions=impressions,
            views=impressions,
            clicks=clicks,
            engagement=engagement,
            total_interactions=engagement,
            interactions_is_calculated=bool(included and missing_eng),
            interactions_included_metrics=included,
            metric_availability={
                "likes": {"status": "available" if likes is not None else "unavailable"},
                "comments": {"status": "available" if comments is not None else "unavailable"},
                "shares": {"status": "available" if shares is not None else "unavailable"},
                "reposts": {"status": "available" if reposts is not None else "unavailable"},
                "saves": {"status": "available" if saves is not None else "unavailable"},
                "impressions": {"status": "available" if impressions is not None else "unavailable"},
                "clicks": {"status": "available" if clicks is not None else "unavailable"},
                "reach": {"status": "unsupported", "reason": "Reach is not exposed on X API v2 public_metrics."},
            },
            data_source="x_api_v2",
            provider_api_version="v2",
        )
