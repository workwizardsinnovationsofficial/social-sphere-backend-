from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
from app.core.config import is_placeholder_value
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
from app.integrations.meta_common import (
    build_meta_failure_outcome,
    build_public_media_url_failure,
    classify_meta_post_status_response,
    parse_meta_graph_error,
)
from app.utils.time import utc_now


class FacebookAdapter(BaseSocialAdapter):
    """Official Meta Graph API adapter for Facebook Pages."""

    platform = SocialPlatform.FACEBOOK

    def _graph_url(self, path: str) -> str:
        ver = self.settings.META_GRAPH_VERSION or "v22.0"
        return f"https://graph.facebook.com/{ver}/{path.lstrip('/')}"

    def is_configured(self) -> bool:
        ok, _ = self.settings.validate_platform_config(self.platform.value)
        return ok

    def get_authorization_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        code_challenge: str | None = None,
    ) -> str:
        self.ensure_configured()
        ver = self.settings.META_GRAPH_VERSION or "v22.0"
        params: dict[str, str] = {
            "client_id": self.settings.FACEBOOK_APP_ID,
            "redirect_uri": redirect_uri,
            "state": state,
            "response_type": "code",
        }
        if self.settings.FACEBOOK_CONFIG_ID and not is_placeholder_value(
            self.settings.FACEBOOK_CONFIG_ID
        ):
            params["config_id"] = self.settings.FACEBOOK_CONFIG_ID
            params["override_default_response_type"] = "true"
        else:
            params["scope"] = (
                "pages_show_list,pages_read_engagement,pages_read_user_content,"
                "pages_manage_posts,pages_manage_engagement,read_insights"
            )
        return f"https://www.facebook.com/{ver}/dialog/oauth?{urlencode(params)}"

    async def exchange_authorization_code(
        self,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str | None = None,
    ) -> OAuthTokenBundle:
        self.ensure_configured()
        default_scopes = [
            "pages_show_list",
            "pages_read_engagement",
            "pages_read_user_content",
            "pages_manage_posts",
            "pages_manage_engagement",
            "read_insights",
        ]
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                self._graph_url("oauth/access_token"),
                params={
                    "client_id": self.settings.FACEBOOK_APP_ID,
                    "client_secret": self.settings.FACEBOOK_APP_SECRET,
                    "redirect_uri": redirect_uri,
                    "code": code,
                },
            )
            if resp.status_code >= 400:
                graph_code, _, mapped_code, err_msg = parse_meta_graph_error(resp)
                raise ExternalProviderException(
                    message=f"Facebook token exchange failed: {err_msg}",
                    code=mapped_code,
                    status_code=401 if graph_code in (100, 190) else 502,
                    details={"status": resp.status_code, "graph_code": graph_code},
                )
            short_data = resp.json()
            access_token = short_data.get("access_token")
            if not access_token:
                raise ExternalProviderException(
                    message="Facebook token exchange response omitted access_token.",
                    status_code=502,
                )
            raw_exp = short_data.get("expires_in")

            # Exchange for long-lived user token (typically 60 days)
            long_resp = await client.get(
                self._graph_url("oauth/access_token"),
                params={
                    "grant_type": "fb_exchange_token",
                    "client_id": self.settings.FACEBOOK_APP_ID,
                    "client_secret": self.settings.FACEBOOK_APP_SECRET,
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

            # Query actual granted permissions when available
            granted_scopes = default_scopes
            perm_resp = await client.get(
                self._graph_url("me/permissions"),
                params={"access_token": access_token},
            )
            if perm_resp.status_code == 200:
                parsed = [
                    str(item["permission"])
                    for item in perm_resp.json().get("data", [])
                    if item.get("status") == "granted" and item.get("permission")
                ]
                if parsed:
                    granted_scopes = parsed

        return OAuthTokenBundle(
            access_token=str(access_token),
            refresh_token=None,
            expires_at=expires_at,
            scopes=granted_scopes,
        )

    async def fetch_account_profile(self, access_token: str) -> SocialProfileCandidate:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                self._graph_url("me"),
                params={"fields": "id,name,picture{url}", "access_token": access_token},
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(message="Failed to fetch Facebook profile.")
            data = resp.json()
        return SocialProfileCandidate(
            platform_account_id=str(data["id"]),
            account_type=AccountType.FACEBOOK_PAGE,
            username=str(data.get("name", data["id"])),
            display_name=str(data.get("name", data["id"])),
            profile_image_url=data.get("picture", {}).get("data", {}).get("url"),
        )

    async def fetch_available_accounts(self, access_token: str) -> list[SocialProfileCandidate]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                self._graph_url("me/accounts"),
                params={
                    "fields": "id,name,username,access_token,picture{url},tasks",
                    "limit": 100,
                    "access_token": access_token,
                },
            )
            if resp.status_code >= 400:
                graph_code, _, mapped_code, err_msg = parse_meta_graph_error(resp)
                raise ExternalProviderException(
                    message=f"Failed to fetch managed Facebook Pages: {err_msg}",
                    code=mapped_code,
                    details={"status": resp.status_code, "graph_code": graph_code},
                )
            data = resp.json()

        candidates: list[SocialProfileCandidate] = []
        for page in data.get("data", []):
            candidates.append(
                SocialProfileCandidate(
                    platform_account_id=str(page["id"]),
                    account_type=AccountType.FACEBOOK_PAGE,
                    username=str(page.get("username") or page.get("name") or page["id"]),
                    display_name=str(page.get("name") or page["id"]),
                    profile_image_url=page.get("picture", {}).get("data", {}).get("url"),
                    page_access_token=page.get("access_token"),
                    metadata={"tasks": page.get("tasks", [])},
                )
            )
        return candidates

    async def fetch_granted_scopes(self, access_token: str) -> list[str]:
        """Inspect actual granted scopes for a Page or User token via Meta debug_token / permissions."""
        scopes: list[str] = []
        app_id = (self.settings.FACEBOOK_APP_ID or "").strip()
        app_secret = (self.settings.FACEBOOK_APP_SECRET or "").strip()
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                if app_id and app_secret and not is_placeholder_value(app_secret):
                    dbg = await client.get(
                        self._graph_url("debug_token"),
                        params={
                            "input_token": access_token,
                            "access_token": f"{app_id}|{app_secret}",
                        },
                    )
                    if dbg.status_code == 200:
                        dbg_data = (dbg.json() or {}).get("data") or {}
                        if dbg_data.get("is_valid") and isinstance(dbg_data.get("scopes"), list):
                            scopes = [str(s) for s in dbg_data["scopes"] if s]
                if not scopes:
                    perm = await client.get(
                        self._graph_url("me/permissions"),
                        params={"access_token": access_token},
                    )
                    if perm.status_code == 200:
                        scopes = [
                            str(item["permission"])
                            for item in (perm.json() or {}).get("data", [])
                            if item.get("status") == "granted" and item.get("permission")
                        ]
        except Exception:
            return scopes
        return scopes

    async def validate_connection(
        self, access_token: str, account: dict[str, Any]
    ) -> tuple[bool, str | None]:
        page_id = account.get("platform_account_id", "me")
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                self._graph_url(str(page_id)),
                params={"fields": "id,name", "access_token": access_token},
            )
        if resp.status_code == 200:
            return True, None
        _, _, _, err_msg = parse_meta_graph_error(resp)
        return False, err_msg or f"Facebook Graph API returned status {resp.status_code}."

    @staticmethod
    def _resolve_content_type(variant_or_snap: dict[str, Any], media_items: list[dict[str, Any]]) -> str:
        raw = str(
            variant_or_snap.get("content_type") or variant_or_snap.get("post_format") or ""
        ).lower().strip()
        if raw in ("text", "photo", "video", "reel", "story"):
            return raw
        if raw == "post":
            videos = [m for m in media_items if m.get("media_type") == MediaType.VIDEO]
            images = [m for m in media_items if m.get("media_type") == MediaType.IMAGE]
            if videos:
                return "video"
            if images:
                return "photo"
            return "text"
        videos = [m for m in media_items if m.get("media_type") == MediaType.VIDEO]
        images = [m for m in media_items if m.get("media_type") == MediaType.IMAGE]
        if videos:
            return "video"
        if images:
            return "photo"
        return "text"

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
        caption = (variant.get("caption") or "").strip()
        hashtags = variant.get("hashtags") or []
        combined = caption
        if hashtags:
            tag_str = " ".join(h if str(h).startswith("#") else f"#{h}" for h in hashtags)
            if tag_str not in combined:
                combined = f"{combined}\n\n{tag_str}".strip()
        if len(combined) > self.capabilities.max_text_length:
            errors.append(
                f"Text with hashtags exceeds Facebook limit ({len(combined)}/{self.capabilities.max_text_length} characters)."
            )

        images = [m for m in media_items if m.get("media_type") == MediaType.IMAGE]
        videos = [m for m in media_items if m.get("media_type") == MediaType.VIDEO]
        if images and videos:
            errors.append("Facebook Page posts cannot mix images and videos in the same post.")

        link_url = (variant.get("link_url") or "").strip()
        if link_url and not (link_url.startswith("http://") or link_url.startswith("https://")):
            errors.append("Facebook link attachment must be a valid http:// or https:// URL.")

        if not media_items and not caption and not hashtags and not link_url:
            errors.append("Facebook Page posts require text or media.")

        ctype = self._resolve_content_type(variant, media_items)
        if ctype == "photo" and not images:
            errors.append("Facebook Photo posts require at least 1 image.")
        elif ctype == "video":
            if len(videos) != 1 or images:
                errors.append("Facebook Video posts require exactly 1 video file.")
        elif ctype == "reel":
            if len(videos) != 1 or images:
                errors.append("Facebook Reels require exactly 1 video file.")
            else:
                dur = videos[0].get("duration_seconds")
                if isinstance(dur, (int, float)) and (dur < 3.0 or dur > 90.0):
                    errors.append(
                        f"Facebook Reels must be between 3 and 90 seconds (currently {dur:.1f}s)."
                    )
        elif ctype == "story":
            if len(media_items) != 1:
                errors.append("Facebook Stories require exactly 1 image or 1 video.")
            elif videos:
                dur = videos[0].get("duration_seconds")
                if isinstance(dur, (int, float)) and dur > 60.0:
                    errors.append(
                        f"Facebook Story videos cannot exceed 60 seconds (currently {dur:.1f}s)."
                    )

        loc_id = (variant.get("location_id") or "").strip()
        if loc_id and not loc_id.isdigit():
            errors.append("Facebook Page location_id must be a numeric Place Page ID.")

        privacy = (variant.get("privacy_status") or "").strip().lower()
        if privacy in ("private", "unlisted"):
            warnings.append(
                "Facebook Page posts always publish publicly on the Page; 'privacy_status' applies only to YouTube and is ignored by Facebook."
            )
        return errors, warnings

    def publish_post_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        snapshot: dict[str, Any],
        uploaded_media: list[dict[str, Any]],
    ) -> PublishOutcome:
        page_id = account["platform_account_id"]
        caption = (snapshot.get("caption") or "").strip()
        hashtags = snapshot.get("hashtags") or []
        if hashtags:
            tag_str = " ".join(h if h.startswith("#") else f"#{h}" for h in hashtags)
            if tag_str not in caption:
                caption = f"{caption}\n\n{tag_str}".strip()

        images = [m for m in uploaded_media if m.get("media_type") == MediaType.IMAGE]
        videos = [m for m in uploaded_media if m.get("media_type") == MediaType.VIDEO]
        ctype = self._resolve_content_type(snapshot, uploaded_media)
        link_url = (snapshot.get("link_url") or "").strip()
        location_id = (snapshot.get("location_id") or "").strip()
        video_title = (snapshot.get("title") or "").strip()
        first_comment = (snapshot.get("first_comment") or "").strip()
        ver = self.settings.META_GRAPH_VERSION or "v22.0"

        video_id: str | None = None
        photo_id: str | None = None
        photo_ids: list[str] = []
        story_id: str | None = None
        reel_id: str | None = None
        pub_type = (
            "story"
            if ctype == "story"
            else (
                "reel"
                if ctype == "reel" and videos
                else (
                    "video"
                    if videos
                    else (
                        "multi_image"
                        if len(images) > 1
                        else ("photo" if len(images) == 1 else "text")
                    )
                )
            )
        )

        try:
            timeout_sec = 90.0 if videos else 30.0
            with httpx.Client(timeout=timeout_sec) as client:
                if ctype == "story" and images:
                    img_url = str(images[0].get("download_url") or "")
                    if not self.is_public_media_url(img_url):
                        return build_public_media_url_failure("Facebook Pages")
                    up_resp = client.post(
                        self._graph_url(f"{page_id}/photos"),
                        data={"url": img_url, "published": "false", "access_token": access_token},
                    )
                    if up_resp.status_code >= 400:
                        return build_meta_failure_outcome(
                            resp=up_resp,
                            platform_prefix="FACEBOOK",
                            retry_after_seconds=self._extract_retry_after(up_resp),
                        )
                    photo_id = str(up_resp.json()["id"])
                    resp = client.post(
                        self._graph_url(f"{page_id}/photo_stories"),
                        data={"photo_id": photo_id, "access_token": access_token},
                    )
                elif ctype == "story" and videos:
                    vid_url = str(videos[0].get("download_url") or "")
                    if not self.is_public_media_url(vid_url):
                        return build_public_media_url_failure("Facebook Pages")
                    start_resp = client.post(
                        self._graph_url(f"{page_id}/video_stories"),
                        data={"upload_phase": "start", "access_token": access_token},
                    )
                    if start_resp.status_code >= 400:
                        return build_meta_failure_outcome(
                            resp=start_resp,
                            platform_prefix="FACEBOOK",
                            retry_after_seconds=self._extract_retry_after(start_resp),
                        )
                    start_data = start_resp.json()
                    video_id = str(start_data.get("video_id") or "")
                    upload_url = str(start_data.get("upload_url") or f"https://rupload.facebook.com/video-upload/{ver}/{video_id}")
                    up_resp = client.post(
                        upload_url,
                        headers={"Authorization": f"OAuth {access_token}", "file_url": vid_url},
                    )
                    if up_resp.status_code >= 400:
                        return build_meta_failure_outcome(
                            resp=up_resp,
                            platform_prefix="FACEBOOK",
                            retry_after_seconds=self._extract_retry_after(up_resp),
                        )
                    resp = client.post(
                        self._graph_url(f"{page_id}/video_stories"),
                        data={
                            "upload_phase": "finish",
                            "video_id": video_id,
                            "access_token": access_token,
                        },
                    )
                elif ctype == "reel" and videos:
                    vid_url = str(videos[0].get("download_url") or "")
                    if not self.is_public_media_url(vid_url):
                        return build_public_media_url_failure("Facebook Pages")
                    start_resp = client.post(
                        self._graph_url(f"{page_id}/video_reels"),
                        data={"upload_phase": "start", "access_token": access_token},
                    )
                    if start_resp.status_code >= 400:
                        return build_meta_failure_outcome(
                            resp=start_resp,
                            platform_prefix="FACEBOOK",
                            retry_after_seconds=self._extract_retry_after(start_resp),
                        )
                    start_data = start_resp.json()
                    video_id = str(start_data.get("video_id") or "")
                    reel_id = video_id or None
                    upload_url = str(start_data.get("upload_url") or f"https://rupload.facebook.com/video-upload/{ver}/{video_id}")
                    up_resp = client.post(
                        upload_url,
                        headers={"Authorization": f"OAuth {access_token}", "file_url": vid_url},
                    )
                    if up_resp.status_code >= 400:
                        return build_meta_failure_outcome(
                            resp=up_resp,
                            platform_prefix="FACEBOOK",
                            retry_after_seconds=self._extract_retry_after(up_resp),
                        )
                    finish_data: dict[str, Any] = {
                        "upload_phase": "finish",
                        "video_id": video_id,
                        "video_state": "PUBLISHED",
                        "description": caption,
                        "access_token": access_token,
                    }
                    if video_title:
                        finish_data["title"] = video_title
                    resp = client.post(self._graph_url(f"{page_id}/video_reels"), data=finish_data)
                elif videos:
                    vid_url = str(videos[0].get("download_url") or "")
                    if not self.is_public_media_url(vid_url):
                        return build_public_media_url_failure("Facebook Pages")
                    vid_data: dict[str, Any] = {
                        "file_url": vid_url,
                        "description": caption,
                        "access_token": access_token,
                    }
                    if video_title:
                        vid_data["title"] = video_title
                    resp = client.post(
                        f"https://graph-video.facebook.com/{ver}/{page_id}/videos",
                        data=vid_data,
                    )
                elif len(images) == 1:
                    img_url = str(images[0].get("download_url") or "")
                    if not self.is_public_media_url(img_url):
                        return build_public_media_url_failure("Facebook Pages")
                    photo_data: dict[str, Any] = {
                        "url": img_url,
                        "caption": caption,
                        "access_token": access_token,
                    }
                    if location_id.isdigit():
                        photo_data["place"] = location_id
                    resp = client.post(
                        self._graph_url(f"{page_id}/photos"),
                        data=photo_data,
                    )
                elif len(images) > 1:
                    attached_media = []
                    for img in images:
                        img_url = str(img.get("download_url") or "")
                        if not self.is_public_media_url(img_url):
                            return build_public_media_url_failure("Facebook Pages")
                        up_resp = client.post(
                            self._graph_url(f"{page_id}/photos"),
                            data={
                                "url": img_url,
                                "published": "false",
                                "access_token": access_token,
                            },
                        )
                        if up_resp.status_code >= 400:
                            return build_meta_failure_outcome(
                                resp=up_resp,
                                platform_prefix="FACEBOOK",
                                retry_after_seconds=self._extract_retry_after(up_resp),
                            )
                        pid_item = str(up_resp.json()["id"])
                        photo_ids.append(pid_item)
                        attached_media.append({"media_fbid": pid_item})

                    import json

                    feed_data: dict[str, Any] = {
                        "message": caption,
                        "attached_media": json.dumps(attached_media),
                        "access_token": access_token,
                    }
                    if location_id.isdigit():
                        feed_data["place"] = location_id
                    resp = client.post(self._graph_url(f"{page_id}/feed"), data=feed_data)
                else:
                    feed_data = {"message": caption, "access_token": access_token}
                    if link_url:
                        feed_data["link"] = link_url
                    if location_id.isdigit():
                        feed_data["place"] = location_id
                    resp = client.post(self._graph_url(f"{page_id}/feed"), data=feed_data)
        except (httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
            return PublishOutcome(
                success=False,
                ambiguous=True,
                error_code="PROVIDER_RESPONSE_LOST",
                error_message=f"Facebook publish request timed out waiting for response: {exc}",
            )
        except httpx.RequestError as exc:
            return PublishOutcome(
                success=False,
                retryable=True,
                error_code="NETWORK_ERROR",
                error_message=f"Network error contacting Facebook: {exc}",
            )

        if resp.status_code >= 400:
            return build_meta_failure_outcome(
                resp=resp,
                platform_prefix="FACEBOOK",
                retry_after_seconds=self._extract_retry_after(resp),
            )

        payload = resp.json() if hasattr(resp, "json") and callable(resp.json) else {}
        if not isinstance(payload, dict):
            payload = {}
        raw_post_id = payload.get("post_id")
        raw_id = payload.get("id")
        if pub_type == "photo" and raw_id and not photo_id:
            photo_id = str(raw_id)
        elif pub_type == "video" and raw_id and not video_id:
            video_id = str(raw_id)
        elif pub_type == "reel":
            if raw_id and not video_id:
                video_id = str(raw_id)
            if video_id and not reel_id:
                reel_id = video_id
        elif pub_type == "story":
            story_id = str(raw_post_id or raw_id or "") or None

        page_post_id: str | None = None
        if raw_post_id:
            page_post_id = str(raw_post_id)
        elif raw_id and pub_type in ("text", "photo", "multi_image"):
            page_post_id = str(raw_id)

        # Preserve video_id when video_reels finish omits post_id/id; keep compound post_id for feed/photos
        if pub_type == "reel":
            post_id = str(raw_post_id or raw_id or video_id or "")
        elif pub_type == "video":
            post_id = str(raw_id or raw_post_id or video_id or "")
        elif pub_type == "story":
            post_id = str(raw_post_id or raw_id or video_id or photo_id or "")
        else:
            post_id = str(raw_post_id or raw_id or "")

        permalink_url = payload.get("permalink_url")
        if not permalink_url:
            if ctype == "reel" and (reel_id or post_id):
                permalink_url = f"https://www.facebook.com/reel/{reel_id or post_id}"
            elif ctype == "story" and post_id:
                permalink_url = f"https://www.facebook.com/{page_id}"
            elif videos and "_" not in post_id:
                permalink_url = f"https://www.facebook.com/{page_id}/videos/{video_id or post_id}"
            else:
                permalink_url = f"https://www.facebook.com/{post_id}"

        provider_ids: dict[str, Any] = {
            "page_id": page_id,
            "publication_type": pub_type,
        }
        if page_post_id:
            provider_ids["page_post_id"] = page_post_id
        if photo_id:
            provider_ids["photo_id"] = photo_id
        if photo_ids:
            provider_ids["photo_ids"] = photo_ids
        if video_id:
            provider_ids["video_id"] = video_id
        if reel_id:
            provider_ids["reel_id"] = reel_id
        if story_id:
            provider_ids["story_id"] = story_id
        if permalink_url:
            provider_ids["permalink_url"] = str(permalink_url)

        extra: dict[str, Any] = {"provider_ids": provider_ids}
        if first_comment and ctype != "story" and post_id:
            try:
                with httpx.Client(timeout=10.0) as c_client:
                    c_resp = c_client.post(
                        self._graph_url(f"{post_id}/comments"),
                        data={"message": first_comment, "access_token": access_token},
                    )
                if c_resp.status_code < 400:
                    extra["first_comment_status"] = "posted"
                    extra["first_comment_id"] = str(c_resp.json().get("id") or "")
                else:
                    extra["first_comment_status"] = "failed"
                    extra["first_comment_error"] = c_resp.text[:200]
            except Exception as exc:
                extra["first_comment_status"] = "failed"
                extra["first_comment_error"] = str(exc)[:200]

        return PublishOutcome(
            success=True,
            external_post_id=post_id,
            external_post_url=str(permalink_url),
            http_status=resp.status_code,
            provider_request_id=resp.headers.get("x-fb-trace-id"),
            extra=extra,
        ) if not (ctype in ("video", "reel") or (ctype == "story" and bool(videos))) else self._attach_initial_video_verification(
            access_token=access_token,
            account=account,
            snapshot=snapshot,
            post_id=post_id,
            permalink_url=str(permalink_url),
            http_status=resp.status_code,
            trace_id=resp.headers.get("x-fb-trace-id"),
            extra=extra,
        )

    def _attach_initial_video_verification(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        snapshot: dict[str, Any],
        post_id: str,
        permalink_url: str,
        http_status: int,
        trace_id: str | None,
        extra: dict[str, Any],
    ) -> PublishOutcome:
        outcome = self.verify_publish_status_sync(
            access_token=access_token,
            account=account,
            snapshot=snapshot,
            external_post_id=post_id,
        )
        if not outcome.success and outcome.error_code != "FACEBOOK_VIDEO_PROCESSING_FAILED":
            # Video upload succeeded; hand off status check asynchronously rather than discarding post_id.
            return PublishOutcome(
                success=True,
                processing_pending=True,
                external_post_id=post_id,
                external_post_url=permalink_url,
                http_status=http_status,
                provider_request_id=trace_id,
                provider_upload_status="uploaded",
                provider_processing_status="processing",
                upload_progress_pct=100,
                status_message="Video uploaded to Facebook. Verifying processing status...",
                extra=extra,
            )
        outcome.http_status = http_status
        outcome.provider_request_id = trace_id
        outcome.external_post_url = outcome.external_post_url or permalink_url
        outcome.extra = {**extra, **(outcome.extra or {})}
        return outcome

    def verify_publish_status_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        snapshot: dict[str, Any],
        external_post_id: str | None,
        creation_id: str | None = None,
    ) -> PublishOutcome:
        """Check Facebook Page post/video/Reel status cleanly without re-uploading."""
        pid = (external_post_id or "").strip()
        if not pid:
            return PublishOutcome(
                success=False,
                error_code="FACEBOOK_MISSING_POST_ID",
                error_message="Facebook post ID is missing.",
            )
        ctype = str((snapshot or {}).get("content_type") or (snapshot or {}).get("post_format") or "post").lower().strip()
        is_video_node = ctype in ("video", "reel") or ("_" not in pid and ctype == "story")
        try:
            with httpx.Client(timeout=12.0) as client:
                fields = "id,permalink_url,status" if is_video_node else "id,permalink_url"
                resp = client.get(
                    self._graph_url(pid),
                    params={"fields": fields, "access_token": access_token},
                )
                if resp.status_code == 400 and "status" in fields:
                    resp = client.get(
                        self._graph_url(pid),
                        params={"fields": "id,permalink_url", "access_token": access_token},
                    )
        except httpx.RequestError:
            return PublishOutcome(
                success=True,
                processing_pending=True,
                retryable=True,
                external_post_id=pid,
                status_message="Verifying Facebook Page publication status...",
            )

        if resp.status_code == 429 or resp.status_code >= 500:
            return PublishOutcome(
                success=True,
                processing_pending=True,
                retryable=True,
                external_post_id=pid,
                status_message="Verifying Facebook Page publication status...",
            )
        if resp.status_code >= 400:
            graph_code, _, mapped_code, err_msg = parse_meta_graph_error(resp)
            if graph_code == 190:
                return PublishOutcome(
                    success=False,
                    external_post_id=pid,
                    error_code="META_TOKEN_EXPIRED",
                    error_message="Facebook access token expired while checking status.",
                )
            return PublishOutcome(
                success=False,
                external_post_id=pid,
                error_code=mapped_code,
                error_message=err_msg,
            )

        data = resp.json() if hasattr(resp, "json") else {}
        if not isinstance(data, dict):
            data = {}
        permalink = data.get("permalink_url")
        status_raw = data.get("status")
        v_status_obj = status_raw if isinstance(status_raw, dict) else {}
        v_state = str(v_status_obj.get("video_status") or "").lower().strip()
        if v_state == "error":
            return PublishOutcome(
                success=False,
                external_post_id=pid,
                external_post_url=permalink,
                provider_processing_status="error",
                error_code="FACEBOOK_VIDEO_PROCESSING_FAILED",
                error_message="Facebook reported a video processing error.",
            )
        if v_state == "processing":
            return PublishOutcome(
                success=True,
                processing_pending=True,
                external_post_id=pid,
                external_post_url=permalink,
                provider_processing_status="processing",
                upload_progress_pct=100,
                status_message="Video uploaded. Facebook is processing your video.",
            )
        return PublishOutcome(
            success=True,
            processing_pending=False,
            external_post_id=pid,
            external_post_url=permalink,
            provider_processing_status=v_state or "ready",
            upload_progress_pct=100,
            status_message="Published successfully on Facebook Page.",
        )

    @staticmethod
    def _infer_publication_type(
        *,
        post_format: str | None = None,
        content_type: str | None = None,
        provider_ids: dict[str, Any] | None = None,
        media_objects: list[dict[str, Any]] | None = None,
    ) -> str:
        pids = provider_ids or {}
        pt = str(pids.get("publication_type") or "").lower().strip()
        if pt in ("text", "photo", "multi_image", "video", "reel", "story"):
            return pt
        ct = (content_type or "").lower().strip()
        if ct in ("text", "photo", "multi_image", "video", "reel", "story"):
            return ct
        fmt = (post_format or "").lower().strip()
        if fmt in ("text", "photo", "multi_image", "video", "reel", "story"):
            return fmt
        objs = media_objects or []
        videos = [m for m in objs if str(m.get("media_type") or "").lower() == "video"]
        images = [m for m in objs if str(m.get("media_type") or "").lower() == "image"]
        if videos:
            return "video"
        if len(images) > 1:
            return "multi_image"
        if len(images) == 1:
            return "photo"
        return "text"

    @staticmethod
    def _post_node_fields(*, minimal: bool = False) -> str:
        if minimal:
            return "id,permalink_url,likes.summary(total_count).limit(0),comments.summary(total_count).limit(0)"
        return (
            "id,permalink_url,"
            "reactions.summary(total_count).limit(0),"
            "likes.summary(total_count).limit(0),"
            "comments.summary(total_count).limit(0),"
            "shares"
        )

    @staticmethod
    def _video_node_fields(*, minimal: bool = False) -> str:
        if minimal:
            return "id,permalink_url,likes.summary(total_count).limit(0),comments.summary(total_count).limit(0)"
        return (
            "id,permalink_url,post_id,length,"
            "likes.summary(total_count).limit(0),"
            "comments.summary(total_count).limit(0),"
            "reactions.summary(total_count).limit(0)"
        )

    @staticmethod
    def _match_feed_post(rows: list[dict[str, Any]], *, page_id: str, raw_id: str) -> dict[str, Any] | None:
        bare = raw_id.split("_")[-1] if "_" in raw_id else raw_id
        compound = f"{page_id}_{bare}" if page_id and bare else raw_id
        for item in rows:
            if not isinstance(item, dict):
                continue
            iid = str(item.get("id") or "")
            if iid in (raw_id, compound) or (bare and iid.endswith(f"_{bare}")):
                return item
            if str(item.get("object_id") or "") == bare:
                return item
        return None

    def fetch_post_status_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
        provider_ids: dict[str, Any] | None = None,
        post_format: str | None = None,
        content_type: str | None = None,
    ) -> dict[str, Any]:
        page_id = str((provider_ids or {}).get("page_id") or account.get("platform_account_id") or "me")
        pub_type = self._infer_publication_type(
            post_format=post_format,
            content_type=content_type,
            provider_ids=provider_ids,
        )
        pids = provider_ids or {}
        try:
            with httpx.Client(timeout=12.0) as client:
                if pub_type == "story" and page_id and page_id != "me":
                    st_resp = client.get(
                        self._graph_url(f"{page_id}/stories"),
                        params={
                            "fields": "id,media_id,post_id,status,creation_time,media_type,url",
                            "limit": 50,
                            "access_token": access_token,
                        },
                    )
                    if st_resp.status_code == 200:
                        rows = (st_resp.json() or {}).get("data") or []
                        targets = {
                            str(v)
                            for v in (external_post_id, pids.get("story_id"), pids.get("video_id"), pids.get("photo_id"))
                            if v
                        }
                        for row in rows:
                            if not isinstance(row, dict):
                                continue
                            if any(str(row.get(k) or "") in targets for k in ("id", "post_id", "media_id")):
                                return {
                                    "supported": True,
                                    "exists": True,
                                    "state": "published",
                                    "permalink": row.get("url"),
                                    "permalink_url": row.get("url"),
                                    "http_status": 200,
                                }
                        return {
                            "supported": True,
                            "exists": None,
                            "state": "published",
                            "reason": "Facebook Story is expired (>24h) or no longer in active Page stories.",
                        }

                target_id = str(
                    (pids.get("video_id") if pub_type in ("video", "reel") else pids.get("page_post_id"))
                    or external_post_id
                )
                resp = client.get(
                    self._graph_url(target_id),
                    params={"fields": "id,permalink_url", "access_token": access_token},
                )
                if resp.status_code >= 400:
                    gc, _, _, _ = parse_meta_graph_error(resp)
                    # Handle #12 singular status / bare numeric post IDs safely via compound ID & Page feed edge
                    if gc == 12 or ("_" not in target_id and pub_type in ("text", "photo", "multi_image")):
                        if page_id and page_id != "me" and "_" not in target_id:
                            cand_resp = client.get(
                                self._graph_url(f"{page_id}_{target_id}"),
                                params={"fields": "id,permalink_url", "access_token": access_token},
                            )
                            if cand_resp.status_code == 200:
                                resp = cand_resp
                        if resp.status_code >= 400 and page_id and page_id != "me":
                            for edge in ("published_posts", "feed"):
                                feed_resp = client.get(
                                    self._graph_url(f"{page_id}/{edge}"),
                                    params={"fields": "id,permalink_url,object_id", "limit": 25, "access_token": access_token},
                                )
                                if feed_resp.status_code == 200:
                                    matched = self._match_feed_post(
                                        (feed_resp.json() or {}).get("data") or [],
                                        page_id=page_id,
                                        raw_id=target_id,
                                    )
                                    if matched is not None:
                                        return {
                                            "supported": True,
                                            "exists": True,
                                            "state": "published",
                                            "permalink": matched.get("permalink_url"),
                                            "permalink_url": matched.get("permalink_url"),
                                            "http_status": 200,
                                        }
                return classify_meta_post_status_response(
                    client=client,
                    resp=resp,
                    verify_url=self._graph_url(page_id),
                    access_token=access_token,
                    platform_label="Facebook",
                )
        except httpx.RequestError as exc:
            return {
                "supported": True,
                "exists": None,
                "state": "synchronization_failed",
                "error_code": "NETWORK_ERROR",
                "reason": f"Network error verifying Facebook publication: {exc}",
            }

    def delete_post_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
        post_format: str | None = None,
        provider_ids: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        pids = provider_ids or {}
        page_id = str(pids.get("page_id") or account.get("platform_account_id") or "")
        fmt = (post_format or pids.get("publication_type") or "").lower().strip()
        if fmt == "story":
            target_id = str(
                pids.get("photo_id") or pids.get("video_id") or pids.get("story_id") or external_post_id
            )
        else:
            target_id = str(
                (pids.get("video_id") if fmt in ("video", "reel") else pids.get("page_post_id"))
                or external_post_id
            )
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.delete(
                    self._graph_url(target_id),
                    params={"access_token": access_token},
                )
                if resp.status_code >= 400 and "_" not in target_id and page_id and fmt not in ("video", "reel", "story"):
                    gc, _, _, _ = parse_meta_graph_error(resp)
                    if gc == 12:
                        resp = client.delete(
                            self._graph_url(f"{page_id}_{target_id}"),
                            params={"access_token": access_token},
                        )
        except httpx.RequestError as exc:
            return {
                "supported": True,
                "success": False,
                "error_code": "NETWORK_ERROR",
                "message": f"Network error contacting Facebook while deleting publication: {exc}",
            }

        if resp.status_code in (200, 204):
            body = resp.json() if resp.content else {"success": True}
            ok = bool(body.get("success", True)) if isinstance(body, dict) else True
            return {"supported": True, "success": ok, "http_status": resp.status_code}

        graph_code, subcode, mapped_code, err_msg = parse_meta_graph_error(resp)
        if resp.status_code == 404 or graph_code == 24 or (graph_code == 100 and subcode == 33):
            return {
                "supported": True,
                "success": False,
                "already_deleted": True,
                "error_code": "PUBLICATION_NOT_FOUND",
                "message": "This Facebook publication no longer exists or was already removed.",
            }
        if graph_code == 190 or resp.status_code == 401:
            return {
                "supported": True,
                "success": False,
                "error_code": "META_TOKEN_EXPIRED",
                "message": "Facebook Page access token expired. Reconnect this account before deleting.",
            }
        if graph_code in (10, 200) or (graph_code is not None and 200 <= graph_code < 300):
            return {
                "supported": True,
                "success": False,
                "error_code": "META_PERMISSION_DENIED",
                "permission_required": ["pages_manage_posts", "pages_manage_engagement"],
                "message": (
                    "Facebook deletion denied: verify pages_manage_posts/pages_manage_engagement scopes "
                    f"and Page management task. Provider said: {err_msg}"
                ),
            }
        return {
            "supported": True,
            "success": False,
            "error_code": mapped_code,
            "message": f"Facebook deletion failed ({resp.status_code}): {err_msg}",
        }

    async def _query_fb_insight_metric_safe(
        self,
        client: httpx.AsyncClient,
        *,
        edge: str,
        metric: str,
        access_token: str,
    ) -> tuple[dict[str, Any] | None, httpx.Response]:
        resp = await client.get(
            self._graph_url(edge),
            params={"metric": metric, "access_token": access_token},
        )
        if resp.status_code != 200:
            return None, resp
        rows = resp.json().get("data") or []
        out: dict[str, Any] = {}
        for row in rows:
            name = row.get("name")
            vals = row.get("values") or []
            if name and vals:
                out[str(name)] = vals[0].get("value")
        return out, resp

    async def _fetch_post_node_resilient(
        self,
        client: httpx.AsyncClient,
        *,
        target_id: str,
        page_id: str,
        access_token: str,
        photo_id: str | None = None,
        allow_photo_probe: bool = False,
    ) -> tuple[httpx.Response, dict[str, Any] | None, dict[str, Any]]:
        """Fetch a Facebook Page post node safely, resolving bare/status IDs to avoid Graph #12."""
        resolved_ids: dict[str, Any] = {}
        resp = await client.get(
            self._graph_url(target_id),
            params={"fields": self._post_node_fields(), "access_token": access_token},
        )
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and data.get("id"):
                resolved_ids["page_post_id"] = str(data["id"])
                return resp, data, resolved_ids

        gc, _, _, _ = parse_meta_graph_error(resp)
        if resp.status_code == 400 and gc == 100:
            min_resp = await client.get(
                self._graph_url(target_id),
                params={"fields": self._post_node_fields(minimal=True), "access_token": access_token},
            )
            if min_resp.status_code == 200:
                data = min_resp.json()
                if isinstance(data, dict) and data.get("id"):
                    resolved_ids["page_post_id"] = str(data["id"])
                    return min_resp, data, resolved_ids
            resp = min_resp
            gc, _, _, _ = parse_meta_graph_error(resp)

        # Resolve singular status (#12), bare IDs without {page_id}_, or photo IDs safely
        needs_reconcile = (
            gc == 12
            or ("_" not in target_id)
            or (resp.status_code == 400 and gc == 100)
        )
        if not needs_reconcile:
            return resp, None, resolved_ids

        if photo_id or (allow_photo_probe and (gc == 12 or "_" not in target_id)):
            pid_probe = photo_id or target_id
            ph_resp = await client.get(
                self._graph_url(pid_probe),
                params={
                    "fields": "id,link,page_story_id,likes.summary(total_count).limit(0),comments.summary(total_count).limit(0),reactions.summary(total_count).limit(0)",
                    "access_token": access_token,
                },
            )
            if ph_resp.status_code == 200:
                ph_data = ph_resp.json() if isinstance(ph_resp.json(), dict) else {}
                resolved_ids["photo_id"] = str(ph_data.get("id") or pid_probe)
                story_pid = ph_data.get("page_story_id")
                if story_pid:
                    resolved_ids["page_post_id"] = str(story_pid)
                    p2_resp = await client.get(
                        self._graph_url(str(story_pid)),
                        params={"fields": self._post_node_fields(), "access_token": access_token},
                    )
                    if p2_resp.status_code == 200 and isinstance(p2_resp.json(), dict):
                        return p2_resp, p2_resp.json(), resolved_ids
                # Return photo metrics if story lookup isn't accessible
                return ph_resp, ph_data, resolved_ids

        if page_id and "_" not in target_id:
            compound = f"{page_id}_{target_id}"
            c_resp = await client.get(
                self._graph_url(compound),
                params={"fields": self._post_node_fields(), "access_token": access_token},
            )
            if c_resp.status_code == 200 and isinstance(c_resp.json(), dict):
                resolved_ids["page_post_id"] = str(c_resp.json().get("id") or compound)
                return c_resp, c_resp.json(), resolved_ids

        if page_id:
            for edge in ("published_posts", "feed"):
                f_resp = await client.get(
                    self._graph_url(f"{page_id}/{edge}"),
                    params={
                        "fields": f"{self._post_node_fields()},object_id",
                        "limit": 25,
                        "access_token": access_token,
                    },
                )
                if f_resp.status_code == 200:
                    matched = self._match_feed_post(
                        (f_resp.json() or {}).get("data") or [],
                        page_id=page_id,
                        raw_id=target_id,
                    )
                    if matched is not None:
                        resolved_ids["page_post_id"] = str(matched.get("id") or target_id)
                        if matched.get("object_id"):
                            resolved_ids["object_id"] = str(matched["object_id"])
                        return f_resp, matched, resolved_ids

        return resp, None, resolved_ids

    async def fetch_analytics(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
        post_format: str | None = None,
        content_type: str | None = None,
        provider_ids: dict[str, Any] | None = None,
        media_objects: list[dict[str, Any]] | None = None,
        published_at: datetime | None = None,
    ) -> AnalyticsOutcome:
        ver = self.settings.META_GRAPH_VERSION or "v22.0"
        pids = dict(provider_ids or {})
        pub_type = self._infer_publication_type(
            post_format=post_format,
            content_type=content_type,
            provider_ids=pids,
            media_objects=media_objects,
        )
        page_id = str(pids.get("page_id") or account.get("platform_account_id") or "")
        tasks = [str(t).upper() for t in ((account.get("metadata") or {}).get("tasks") or [])]
        has_analyze_task = (not tasks) or ("ANALYZE" in tasks) or ("MANAGE" in tasks)

        is_story = pub_type == "story"
        is_reel = pub_type == "reel"
        is_video = pub_type in ("video", "reel")
        resolved_pids: dict[str, Any] = {
            **pids,
            **({"page_id": page_id} if page_id else {}),
            "publication_type": pub_type,
        }

        try:
            async with httpx.AsyncClient(timeout=18.0) as client:
                data: dict[str, Any] | None = None
                node_resp: httpx.Response | None = None

                if is_story:
                    if page_id:
                        st_list_resp = await client.get(
                            self._graph_url(f"{page_id}/stories"),
                            params={
                                "fields": "id,media_id,post_id,status,creation_time,media_type,url",
                                "limit": 50,
                                "access_token": access_token,
                            },
                        )
                        if st_list_resp.status_code == 200:
                            targets = {
                                str(v)
                                for v in (
                                    external_post_id,
                                    pids.get("story_id"),
                                    pids.get("video_id"),
                                    pids.get("photo_id"),
                                )
                                if v
                            }
                            for row in (st_list_resp.json() or {}).get("data") or []:
                                if isinstance(row, dict) and any(
                                    str(row.get(k) or "") in targets for k in ("id", "post_id", "media_id")
                                ):
                                    data = row
                                    node_resp = st_list_resp
                                    if row.get("media_id"):
                                        resolved_pids["story_id"] = str(row.get("post_id") or row.get("id") or external_post_id)
                                    break
                        elif st_list_resp.status_code >= 400 and st_list_resp.status_code != 404:
                            node_resp = st_list_resp

                    if data is None:
                        direct_st = await client.get(
                            self._graph_url(external_post_id),
                            params={"fields": "id,media_type,url,creation_time", "access_token": access_token},
                        )
                        if direct_st.status_code == 200 and isinstance(direct_st.json(), dict):
                            node_resp = direct_st
                            data = direct_st.json()
                        elif node_resp is None:
                            node_resp = direct_st

                    if data is None:
                        expired = published_at is not None and (utc_now() - published_at) >= timedelta(hours=24)
                        if expired:
                            return AnalyticsOutcome(
                                supported=False,
                                story_status="expired",
                                error_code="STORY_EXPIRED",
                                unsupported_reason="Facebook Story expired after 24 hours; live metrics are no longer returned by Meta.",
                                preserve_cached_on_failure=True,
                                provider_ids=resolved_pids,
                                data_source="meta_graph_api",
                                provider_api_version=ver,
                            )
                        assert node_resp is not None
                        if node_resp.status_code == 200:
                            # Page stories list succeeded, yet active story wasn't matched (<24h)
                            return AnalyticsOutcome(
                                supported=True,
                                story_status="active",
                                metric_availability={
                                    "views": {
                                        "status": "unsupported",
                                        "reason": "Meta Graph API does not expose organic Facebook Page Story views.",
                                    },
                                    "reach": {
                                        "status": "unsupported",
                                        "reason": "Meta Graph API does not expose organic Facebook Page Story reach.",
                                    },
                                },
                                provider_ids=resolved_pids,
                                data_source="meta_graph_api",
                                provider_api_version=ver,
                            )

                elif is_video:
                    video_target_id = str(pids.get("video_id") or external_post_id)
                    page_post_target_id: str | None = (
                        str(pids["page_post_id"]) if pids.get("page_post_id") else None
                    )
                    # If caller stored a compound {page_id}_{post_id} for a video, extract object_id (video_id)
                    if "_" in video_target_id and not pids.get("video_id"):
                        page_post_target_id = video_target_id
                        p_lookup = await client.get(
                            self._graph_url(video_target_id),
                            params={"fields": f"{self._post_node_fields()},object_id", "access_token": access_token},
                        )
                        if p_lookup.status_code == 200 and isinstance(p_lookup.json(), dict):
                            p_json = p_lookup.json()
                            if p_json.get("object_id"):
                                video_target_id = str(p_json["object_id"])
                                resolved_pids["video_id"] = video_target_id
                                resolved_pids["page_post_id"] = page_post_target_id

                    node_resp = await client.get(
                        self._graph_url(video_target_id),
                        params={"fields": self._video_node_fields(), "access_token": access_token},
                    )
                    if node_resp.status_code == 400:
                        gc, _, _, _ = parse_meta_graph_error(node_resp)
                        if gc == 100:
                            node_resp = await client.get(
                                self._graph_url(video_target_id),
                                params={"fields": self._video_node_fields(minimal=True), "access_token": access_token},
                            )
                        elif gc == 12 and page_id:
                            # Handle bare status/post ID stored on an older video publication
                            node_resp, data, rec_ids = await self._fetch_post_node_resilient(
                                client,
                                target_id=video_target_id,
                                page_id=page_id,
                                access_token=access_token,
                            )
                            resolved_pids.update(rec_ids)
                            if rec_ids.get("object_id"):
                                video_target_id = str(rec_ids["object_id"])
                                resolved_pids["video_id"] = video_target_id
                            elif rec_ids.get("page_post_id") and "_" in str(rec_ids["page_post_id"]):
                                page_post_target_id = str(rec_ids["page_post_id"])
                    if node_resp.status_code == 200 and data is None:
                        raw_json = node_resp.json()
                        if isinstance(raw_json, dict):
                            data = raw_json
                            resolved_pids["video_id"] = str(data.get("id") or video_target_id)
                            if is_reel:
                                resolved_pids["reel_id"] = resolved_pids["video_id"]
                            if data.get("post_id") and not page_post_target_id:
                                raw_post_ref = str(data["post_id"])
                                page_post_target_id = (
                                    raw_post_ref
                                    if ("_" in raw_post_ref or not page_id)
                                    else f"{page_id}_{raw_post_ref}"
                                )
                                resolved_pids["page_post_id"] = page_post_target_id

                    # Enrich Video/Reel with associated Page Post node (shares & post_media_view) if post_id exists
                    post_shares_fallback: int | None = None
                    if data is not None and page_post_target_id and page_post_target_id != video_target_id:
                        pp_resp = await client.get(
                            self._graph_url(page_post_target_id),
                            params={"fields": self._post_node_fields(), "access_token": access_token},
                        )
                        if pp_resp.status_code == 200 and isinstance(pp_resp.json(), dict):
                            pp_data = pp_resp.json()
                            if isinstance(pp_data.get("shares"), dict) and isinstance(
                                pp_data["shares"].get("count"), int
                            ):
                                post_shares_fallback = int(pp_data["shares"]["count"])
                            if not data.get("permalink_url") and pp_data.get("permalink_url"):
                                data["permalink_url"] = pp_data["permalink_url"]
                else:
                    target_post_id = str(pids.get("page_post_id") or external_post_id)
                    node_resp, data, rec_ids = await self._fetch_post_node_resilient(
                        client,
                        target_id=target_post_id,
                        page_id=page_id,
                        access_token=access_token,
                        photo_id=str(pids["photo_id"]) if pids.get("photo_id") else None,
                        allow_photo_probe=(pub_type == "photo"),
                    )
                    resolved_pids.update(rec_ids)
                    if rec_ids.get("page_post_id"):
                        target_post_id = str(rec_ids["page_post_id"])

                if data is None and node_resp is not None and node_resp.status_code >= 400:
                    graph_code, subcode, mapped_code, err_msg = parse_meta_graph_error(node_resp)
                    if graph_code == 190 or node_resp.status_code == 401:
                        return AnalyticsOutcome(
                            supported=False,
                            error_code="META_TOKEN_EXPIRED",
                            permission_required=["read_insights", "pages_read_engagement", "pages_show_list"],
                            unsupported_reason="Facebook Page access token expired. Reconnect your Page to refresh insights.",
                            preserve_cached_on_failure=True,
                            provider_ids=resolved_pids,
                            data_source="meta_graph_api",
                            provider_api_version=ver,
                        )
                    if mapped_code == "META_RATE_LIMITED" or node_resp.status_code >= 500:
                        return AnalyticsOutcome(
                            supported=False,
                            error_code=mapped_code,
                            unsupported_reason=f"Temporary Facebook API error: {err_msg}",
                            temporary_failure=True,
                            preserve_cached_on_failure=True,
                            provider_ids=resolved_pids,
                            data_source="meta_graph_api",
                            provider_api_version=ver,
                        )
                    if graph_code in (10, 200) or (graph_code is not None and 200 <= graph_code < 300):
                        task_note = (
                            ""
                            if has_analyze_task
                            else " Your Facebook user role also appears to lack the Page ANALYZE task."
                        )
                        return AnalyticsOutcome(
                            supported=False,
                            error_code="META_PERMISSION_DENIED",
                            permission_required=["read_insights", "pages_read_engagement", "pages_show_list"],
                            unsupported_reason=(
                                f"Facebook Page insights require read_insights and pages_read_engagement permissions.{task_note} ({err_msg})"
                            ),
                            preserve_cached_on_failure=True,
                            provider_ids=resolved_pids,
                            data_source="meta_graph_api",
                            provider_api_version=ver,
                        )
                    if node_resp.status_code == 404 or graph_code == 24 or (graph_code == 100 and subcode == 33):
                        if is_story and published_at and (utc_now() - published_at) >= timedelta(hours=24):
                            return AnalyticsOutcome(
                                supported=False,
                                story_status="expired",
                                error_code="STORY_EXPIRED",
                                unsupported_reason="Facebook Story expired after 24 hours; live metrics are no longer returned by Meta.",
                                preserve_cached_on_failure=True,
                                provider_ids=resolved_pids,
                                data_source="meta_graph_api",
                                provider_api_version=ver,
                            )
                        page_probe = (
                            await client.get(
                                self._graph_url(page_id or "me"),
                                params={"fields": "id", "access_token": access_token},
                            )
                            if page_id
                            else None
                        )
                        if page_probe is not None and page_probe.status_code == 200:
                            return AnalyticsOutcome(
                                supported=False,
                                external_post_deleted=True,
                                error_code="PUBLICATION_DELETED_EXTERNALLY",
                                unsupported_reason="This Facebook publication could not be found and appears to have been deleted.",
                                preserve_cached_on_failure=True,
                                provider_ids=resolved_pids,
                                data_source="meta_graph_api",
                                provider_api_version=ver,
                            )
                        return AnalyticsOutcome(
                            supported=False,
                            error_code="META_PERMISSION_DENIED",
                            permission_required=["read_insights", "pages_read_engagement"],
                            unsupported_reason=f"Facebook publication insights inaccessible ({err_msg}). Reconnect Page with insights permissions.",
                            preserve_cached_on_failure=True,
                            provider_ids=resolved_pids,
                            data_source="meta_graph_api",
                            provider_api_version=ver,
                        )
                    return AnalyticsOutcome(
                        supported=False,
                        error_code=mapped_code,
                        unsupported_reason=f"Facebook Graph API error: {err_msg}",
                        preserve_cached_on_failure=True,
                        provider_ids=resolved_pids,
                        data_source="meta_graph_api",
                        provider_api_version=ver,
                    )

                assert data is not None
                permalink = data.get("permalink_url") or data.get("url")
                if permalink:
                    resolved_pids["permalink_url"] = str(permalink)
                if is_story:
                    expired = (
                        published_at is not None and (utc_now() - published_at) >= timedelta(hours=24)
                    )
                    return AnalyticsOutcome(
                        supported=True,
                        story_status="expired" if expired else "active",
                        metric_availability={
                            "views": {
                                "status": "unsupported",
                                "reason": "Meta Graph API does not expose organic Facebook Page Story views.",
                            },
                            "reach": {
                                "status": "unsupported",
                                "reason": "Meta Graph API does not expose organic Facebook Page Story reach.",
                            },
                        },
                        provider_media={"permalink": permalink, "media_type": data.get("media_type")},
                        provider_ids=resolved_pids,
                        data_source="meta_graph_api",
                        provider_api_version=ver,
                    )

                likes = (
                    (data.get("reactions") or {}).get("summary", {}).get("total_count")
                    if isinstance(data.get("reactions"), dict)
                    else None
                )
                if likes is None and isinstance(data.get("likes"), dict):
                    likes = (data.get("likes") or {}).get("summary", {}).get("total_count")
                comments = (
                    (data.get("comments") or {}).get("summary", {}).get("total_count")
                    if isinstance(data.get("comments"), dict)
                    else None
                )
                shares = (
                    (data.get("shares") or {}).get("count")
                    if isinstance(data.get("shares"), dict)
                    else None
                )

                views: int | None = data.get("views") if isinstance(data.get("views"), int) else None
                impressions: int | None = None
                reach: int | None = None
                clicks: int | None = None
                avg_watch_ms: int | None = None
                total_watch_ms: int | None = None
                replays: int | None = None
                video_3s_views: int | None = None
                reactions_breakdown: dict[str, int] = {}
                top_sources: list[dict[str, Any]] = []
                insights_perm_missing = False
                insights_err_reason: str | None = None
                source_map: dict[str, str] = {}

                if is_video:
                    if shares is None and post_shares_fallback is not None:
                        shares = post_shares_fallback
                    vid_edge_id = str(resolved_pids.get("video_id") or external_post_id)
                    candidate_metrics = (
                        [
                            "blue_reels_play_count",
                            "fb_reels_total_plays",
                            "fb_reels_replay_count",
                            "post_video_views",
                            "total_video_views",
                            "total_video_views_unique",
                            "total_video_impressions",
                            "total_video_impressions_unique",
                            "post_impressions_unique",
                            "post_video_avg_time_watched",
                            "post_video_view_time",
                            "total_video_avg_time_watched",
                            "total_video_view_total_time",
                            "total_video_view_time",
                            "total_video_views_by_distribution_type",
                            "total_video_reactions_by_type_total",
                        ]
                        if is_reel
                        else [
                            "total_video_views",
                            "total_video_views_unique",
                            "total_video_impressions",
                            "total_video_impressions_unique",
                            "total_video_avg_time_watched",
                            "total_video_view_total_time",
                            "total_video_view_time",
                            "total_video_views_by_distribution_type",
                            "total_video_reactions_by_type_total",
                        ]
                    )
                    collected_vid: dict[str, Any] = {}
                    grouped_res, grouped_resp = await self._query_fb_insight_metric_safe(
                        client,
                        edge=f"{vid_edge_id}/video_insights",
                        metric=",".join(candidate_metrics[:4]),
                        access_token=access_token,
                    )
                    if grouped_res:
                        collected_vid.update(grouped_res)
                    else:
                        gc_g, _, _, msg_g = parse_meta_graph_error(grouped_resp)
                        if gc_g in (10, 200) or (gc_g is not None and 200 <= gc_g < 300):
                            insights_perm_missing = True
                            insights_err_reason = msg_g

                    if not insights_perm_missing:
                        for metric_name in candidate_metrics:
                            if metric_name in collected_vid:
                                continue
                            m_res, m_resp = await self._query_fb_insight_metric_safe(
                                client,
                                edge=f"{vid_edge_id}/video_insights",
                                metric=metric_name,
                                access_token=access_token,
                            )
                            if m_res:
                                collected_vid.update(m_res)
                            else:
                                gc_m, _, _, msg_m = parse_meta_graph_error(m_resp)
                                if gc_m in (10, 200):
                                    insights_perm_missing = True
                                    insights_err_reason = msg_m
                                    break

                    for k_3s in ("total_video_views", "post_video_views"):
                        if isinstance(collected_vid.get(k_3s), int):
                            video_3s_views = collected_vid[k_3s]
                            break

                    for k_play in (
                        "blue_reels_play_count",
                        "fb_reels_total_plays",
                        "post_video_views",
                        "total_video_views",
                    ):
                        val = collected_vid.get(k_play)
                        if isinstance(val, int):
                            views = val
                            source_map["views"] = k_play
                            break
                    for k_reach in (
                        "total_video_views_unique",
                        "total_video_impressions_unique",
                        "post_impressions_unique",
                    ):
                        val = collected_vid.get(k_reach)
                        if isinstance(val, int):
                            reach = val
                            source_map["reach"] = k_reach
                            break
                    if isinstance(collected_vid.get("total_video_impressions"), int):
                        impressions = collected_vid["total_video_impressions"]
                        source_map["impressions"] = "total_video_impressions"
                    for k_avg in ("post_video_avg_time_watched", "total_video_avg_time_watched"):
                        val = collected_vid.get(k_avg)
                        if isinstance(val, int):
                            avg_watch_ms = val
                            source_map["avg_watch_time_ms"] = k_avg
                            break
                    for k_tot in ("post_video_view_time", "total_video_view_total_time", "total_video_view_time"):
                        val = collected_vid.get(k_tot)
                        if isinstance(val, int):
                            total_watch_ms = val
                            source_map["total_watch_time_ms"] = k_tot
                            break
                    if isinstance(collected_vid.get("fb_reels_replay_count"), int):
                        replays = collected_vid["fb_reels_replay_count"]
                    raw_dist = collected_vid.get("total_video_views_by_distribution_type")
                    if isinstance(raw_dist, dict):
                        dist_rows = [
                            (dk.replace("_", " ").title(), dv)
                            for dk, dv in raw_dist.items()
                            if isinstance(dk, str) and isinstance(dv, int) and dv > 0
                        ]
                        dist_total = sum(v for _, v in dist_rows)
                        if dist_total > 0:
                            top_sources = [
                                {
                                    "label": lbl,
                                    "value": cnt,
                                    "pct": round((cnt / dist_total) * 100.0, 1),
                                }
                                for lbl, cnt in sorted(dist_rows, key=lambda x: -x[1])
                            ]
                    raw_react = collected_vid.get("total_video_reactions_by_type_total")
                    if isinstance(raw_react, dict):
                        reactions_breakdown = {
                            rk.lower(): rv
                            for rk, rv in raw_react.items()
                            if isinstance(rk, str) and isinstance(rv, int)
                        }
                else:
                    post_insights_id = str(resolved_pids.get("page_post_id") or data.get("id") or external_post_id)
                    collected_post: dict[str, Any] = {}
                    # Query v22+ Page Post insights metrics first, then probe isolated fallbacks
                    if "_" in post_insights_id:
                        modern_res, modern_resp = await self._query_fb_insight_metric_safe(
                            client,
                            edge=f"{post_insights_id}/insights",
                            metric="post_media_view,post_total_media_view_unique",
                            access_token=access_token,
                        )
                        if modern_res:
                            collected_post.update(modern_res)
                        else:
                            gc_p, _, _, msg_p = parse_meta_graph_error(modern_resp)
                            if gc_p in (10, 200) or (gc_p is not None and 200 <= gc_p < 300):
                                insights_perm_missing = True
                                insights_err_reason = msg_p

                        if not insights_perm_missing:
                            extra_candidates = []
                            if "post_media_view" not in collected_post:
                                extra_candidates.append("post_impressions")
                            if "post_total_media_view_unique" not in collected_post:
                                extra_candidates.append("post_impressions_unique")
                            extra_candidates.extend(["post_clicks", "post_reactions_by_type_total"])
                            for metric_name in extra_candidates:
                                m_res, m_resp = await self._query_fb_insight_metric_safe(
                                    client,
                                    edge=f"{post_insights_id}/insights",
                                    metric=metric_name,
                                    access_token=access_token,
                                )
                                if m_res:
                                    collected_post.update(m_res)

                    if isinstance(collected_post.get("post_media_view"), int):
                        views = collected_post["post_media_view"]
                        impressions = collected_post["post_media_view"]
                        source_map["views"] = "post_media_view"
                        source_map["impressions"] = "post_media_view"
                    elif isinstance(collected_post.get("post_impressions"), int):
                        impressions = collected_post["post_impressions"]
                        views = impressions
                        source_map["impressions"] = "post_impressions"
                        source_map["views"] = "post_impressions"

                    if isinstance(collected_post.get("post_total_media_view_unique"), int):
                        reach = collected_post["post_total_media_view_unique"]
                        source_map["reach"] = "post_total_media_view_unique"
                    elif isinstance(collected_post.get("post_impressions_unique"), int):
                        reach = collected_post["post_impressions_unique"]
                        source_map["reach"] = "post_impressions_unique"

                    if isinstance(collected_post.get("post_clicks"), int):
                        clicks = collected_post["post_clicks"]
                        source_map["clicks"] = "post_clicks"
                    raw_react = collected_post.get("post_reactions_by_type_total")
                    if isinstance(raw_react, dict):
                        reactions_breakdown = {
                            rk.lower(): rv
                            for rk, rv in raw_react.items()
                            if isinstance(rk, str) and isinstance(rv, int)
                        }
                        if likes is None and reactions_breakdown:
                            likes = sum(reactions_breakdown.values())

                    # If post_reactions_by_type_total is deprecated/unavailable on /insights, probe reaction types on the post node
                    if not reactions_breakdown and isinstance(likes, int) and likes > 0 and "_" in post_insights_id:
                        r_aliases = (
                            "reactions.type(LIKE).limit(0).summary(total_count).as(r_like),"
                            "reactions.type(LOVE).limit(0).summary(total_count).as(r_love),"
                            "reactions.type(WOW).limit(0).summary(total_count).as(r_wow),"
                            "reactions.type(HAHA).limit(0).summary(total_count).as(r_haha),"
                            "reactions.type(SAD).limit(0).summary(total_count).as(r_sad),"
                            "reactions.type(ANGRY).limit(0).summary(total_count).as(r_angry)"
                        )
                        r_resp = await client.get(
                            self._graph_url(post_insights_id),
                            params={"fields": r_aliases, "access_token": access_token},
                        )
                        if r_resp.status_code == 200 and isinstance(r_resp.json(), dict):
                            r_json = r_resp.json()
                            for r_key in ("like", "love", "wow", "haha", "sad", "angry"):
                                cnt = (r_json.get(f"r_{r_key}") or {}).get("summary", {}).get("total_count")
                                if isinstance(cnt, int) and cnt > 0:
                                    reactions_breakdown[r_key] = cnt

        except httpx.RequestError as exc:
            return AnalyticsOutcome(
                supported=False,
                error_code="NETWORK_ERROR",
                unsupported_reason=f"Network error contacting Facebook Graph API: {exc}",
                temporary_failure=True,
                preserve_cached_on_failure=True,
                provider_ids=resolved_pids,
                data_source="meta_graph_api",
                provider_api_version=ver,
            )

        eng_parts = [("likes", likes), ("comments", comments), ("shares", shares)]
        included = [name for name, val in eng_parts if isinstance(val, int)]
        missing_eng = [name for name, val in eng_parts if not isinstance(val, int)]
        engagement = sum(val for _, val in eng_parts if isinstance(val, int)) if included else None
        is_partial = bool(included and missing_eng)

        def _status_entry(val: Any, name: str, unsupported_note: str | None = None) -> dict[str, Any]:
            if isinstance(val, (int, float)):
                return {
                    "status": "available",
                    "source_metric": source_map.get(name),
                }
            if insights_perm_missing and name in (
                "views",
                "reach",
                "impressions",
                "clicks",
                "avg_watch_time_ms",
                "total_watch_time_ms",
            ):
                return {
                    "status": "permission_required",
                    "reason": insights_err_reason or "Requires read_insights permission.",
                }
            if unsupported_note:
                return {"status": "unsupported", "reason": unsupported_note}
            return {
                "status": "unavailable",
                "reason": f"Facebook Graph API {ver} did not return {name} for this {pub_type}.",
            }

        availability: dict[str, dict[str, Any]] = {
            "likes": _status_entry(likes, "likes"),
            "comments": _status_entry(comments, "comments"),
            "shares": _status_entry(
                shares,
                "shares",
                "Shares field is not exposed directly on this Facebook Video/Reel edge." if is_video else None,
            ),
            "views": _status_entry(views, "views"),
            "reach": _status_entry(reach, "reach"),
            "impressions": _status_entry(impressions, "impressions"),
        }
        if not is_video:
            availability["clicks"] = _status_entry(clicks, "clicks")
        else:
            availability["avg_watch_time_ms"] = _status_entry(avg_watch_ms, "avg_watch_time_ms")
            availability["total_watch_time_ms"] = _status_entry(total_watch_ms, "total_watch_time_ms")
            availability["replays"] = _status_entry(
                replays,
                "replays",
                "Replays count is only exposed on Facebook Reels." if not is_reel else None,
            )
            availability["video_3s_views"] = _status_entry(video_3s_views, "video_3s_views")
        availability["saves"] = {
            "status": "unsupported",
            "reason": "Saves metric is not exposed by Facebook Page Post Insights.",
        }
        availability["profile_visits"] = {
            "status": "unsupported",
            "reason": "Profile visits metric is Instagram-specific and not applicable to Facebook.",
        }

        return AnalyticsOutcome(
            supported=True,
            likes=likes,
            comments=comments,
            shares=shares,
            views=views,
            impressions=impressions,
            reach=reach,
            clicks=clicks,
            avg_watch_time_ms=avg_watch_ms,
            total_watch_time_ms=total_watch_ms,
            replays=replays,
            video_3s_views=video_3s_views,
            reactions_breakdown=reactions_breakdown,
            top_sources_of_views=top_sources,
            engagement=engagement,
            total_interactions=engagement,
            interactions_is_calculated=is_partial,
            interactions_included_metrics=included,
            metric_availability=availability,
            provider_media={"permalink": permalink} if permalink else {},
            provider_ids=resolved_pids,
            permission_required=(
                ["read_insights"] if insights_perm_missing else []
            ),
            data_source="meta_graph_api",
            provider_api_version=ver,
        )
