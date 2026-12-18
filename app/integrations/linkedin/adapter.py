import re
import time
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from app.core.capabilities import parse_oauth_scopes, resolve_linkedin_author_urn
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


class LinkedInAdapter(BaseSocialAdapter):
    """Official LinkedIn REST API adapter for personal profiles & authorized organization pages."""

    platform = SocialPlatform.LINKEDIN

    def is_configured(self) -> bool:
        return bool(self.settings.LINKEDIN_CLIENT_ID and self.settings.LINKEDIN_CLIENT_SECRET)

    def _rest_headers(self, access_token: str) -> dict[str, str]:
        api_ver = getattr(self.settings, "LINKEDIN_API_VERSION", "") or "202601"
        return {
            "Authorization": f"Bearer {access_token}",
            "LinkedIn-Version": api_ver,
            "X-Restli-Protocol-Version": "2.0.0",
            "Content-Type": "application/json",
        }

    def get_authorization_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        code_challenge: str | None = None,
    ) -> str:
        self.ensure_configured()
        scopes = ["openid", "profile", "email", "w_member_social"]
        if getattr(self.settings, "LINKEDIN_ENABLE_MEMBER_READ", False):
            scopes.append("r_member_social")
        if getattr(self.settings, "LINKEDIN_ENABLE_MEMBER_ANALYTICS", False):
            scopes.append("r_member_postAnalytics")
        if getattr(self.settings, "LINKEDIN_ENABLE_ORG_SCOPES", False):
            scopes.extend(["r_organization_social", "w_organization_social", "rw_organization_admin"])
        params = {
            "response_type": "code",
            "client_id": self.settings.LINKEDIN_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": " ".join(scopes),
        }
        return f"https://www.linkedin.com/oauth/v2/authorization?{urlencode(params)}"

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
                "https://www.linkedin.com/oauth/v2/accessToken",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "client_id": self.settings.LINKEDIN_CLIENT_ID,
                    "client_secret": self.settings.LINKEDIN_CLIENT_SECRET,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(
                    message="LinkedIn OAuth token exchange failed.",
                    details={"status": resp.status_code},
                )
            data = resp.json()

        expires_in = int(data.get("expires_in", 5184000))
        refresh_expires_in = data.get("refresh_token_expires_in")
        return OAuthTokenBundle(
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token"),
            expires_at=utc_now() + timedelta(seconds=expires_in),
            refresh_expires_at=(
                utc_now() + timedelta(seconds=int(refresh_expires_in))
                if refresh_expires_in
                else None
            ),
            scopes=parse_oauth_scopes(data.get("scope", "")),
            raw=data,
        )

    async def refresh_access_token(self, refresh_token: str) -> OAuthTokenBundle:
        self.ensure_configured()
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://www.linkedin.com/oauth/v2/accessToken",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": self.settings.LINKEDIN_CLIENT_ID,
                    "client_secret": self.settings.LINKEDIN_CLIENT_SECRET,
                },
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(message="LinkedIn refresh token failed.")
            data = resp.json()
        return OAuthTokenBundle(
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token") or refresh_token,
            expires_at=utc_now() + timedelta(seconds=int(data.get("expires_in", 5184000))),
            scopes=parse_oauth_scopes(data.get("scope", "")),
            raw=data,
        )

    def refresh_access_token_sync(self, refresh_token: str) -> OAuthTokenBundle:
        self.ensure_configured()
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(
                "https://www.linkedin.com/oauth/v2/accessToken",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": self.settings.LINKEDIN_CLIENT_ID,
                    "client_secret": self.settings.LINKEDIN_CLIENT_SECRET,
                },
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(message="LinkedIn refresh token failed.")
            data = resp.json()
        return OAuthTokenBundle(
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token") or refresh_token,
            expires_at=utc_now() + timedelta(seconds=int(data.get("expires_in", 5184000))),
            scopes=parse_oauth_scopes(data.get("scope", "")),
            raw=data,
        )

    @staticmethod
    def safe_member_handle(data: dict[str, Any], person_id: str) -> str:
        """Build a non-email public handle for LinkedIn personal profiles."""
        vanity = str(data.get("vanityName") or "").strip()
        if vanity and "@" not in vanity:
            return vanity
        display = str(
            data.get("name")
            or f"{data.get('given_name', '')} {data.get('family_name', '')}".strip()
        ).strip()
        slug = re.sub(r"[^a-z0-9]+", "-", display.lower()).strip("-")
        if slug:
            return slug[:48]
        return f"member-{person_id}"

    async def fetch_userinfo(self, access_token: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                "https://api.linkedin.com/v2/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(message="Failed to fetch LinkedIn profile.")
            return dict(resp.json())

    async def fetch_account_profile(self, access_token: str) -> SocialProfileCandidate:
        data = await self.fetch_userinfo(access_token)
        person_id = str(data["sub"]).strip()
        meta: dict[str, Any] = {"sub": person_id}
        if data.get("email"):
            meta["email"] = str(data["email"]).strip()
        return SocialProfileCandidate(
            platform_account_id=f"urn:li:person:{person_id}",
            account_type=AccountType.LINKEDIN_PERSON,
            username=self.safe_member_handle(data, person_id),
            display_name=data.get("name") or person_id,
            profile_image_url=data.get("picture"),
            metadata=meta,
        )

    async def fetch_available_accounts(self, access_token: str) -> list[SocialProfileCandidate]:
        accounts = [await self.fetch_account_profile(access_token)]
        seen_urns = {accounts[0].platform_account_id}
        # Query authorized organization pages if Community Management API scopes were granted
        async with httpx.AsyncClient(timeout=15.0) as client:
            org_resp = await client.get(
                "https://api.linkedin.com/rest/organizationAcls",
                params={"q": "roleAssignee", "state": "APPROVED"},
                headers=self._rest_headers(access_token),
            )
            if org_resp.status_code == 200:
                allowed_roles = {
                    "ADMINISTRATOR",
                    "CONTENT_ADMINISTRATOR",
                    "DIRECT_SPONSORED_CONTENT_POSTER",
                }
                for elem in org_resp.json().get("elements", []):
                    role = str(elem.get("role") or "").upper()
                    if role and role not in allowed_roles:
                        continue
                    org_urn = elem.get("organization")
                    if org_urn and org_urn not in seen_urns:
                        seen_urns.add(org_urn)
                        org_id = org_urn.split(":")[-1]
                        org_name = f"LinkedIn Organization {org_id}"
                        try:
                            detail_resp = await client.get(
                                f"https://api.linkedin.com/rest/organizations/{org_id}",
                                headers=self._rest_headers(access_token),
                            )
                            if detail_resp.status_code == 200:
                                org_name = str(
                                    detail_resp.json().get("localizedName") or org_name
                                )
                        except httpx.RequestError:
                            pass
                        accounts.append(
                            SocialProfileCandidate(
                                platform_account_id=org_urn,
                                account_type=AccountType.LINKEDIN_ORGANIZATION,
                                username=f"org-{org_id}",
                                display_name=org_name,
                                metadata={"organization_urn": org_urn, "org_role": role or "ADMINISTRATOR"},
                            )
                        )
        return accounts

    async def validate_connection(
        self, access_token: str, account: dict[str, Any]
    ) -> tuple[bool, str | None]:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                "https://api.linkedin.com/v2/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        if resp.status_code == 200:
            return True, None
        return False, f"LinkedIn API returned status {resp.status_code}."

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
        resolved_urn, is_org = resolve_linkedin_author_urn(account)
        if not resolved_urn:
            errors.append(
                "LinkedIn author URN is invalid (email addresses cannot be used as LinkedIn author IDs). Reconnect or validate your LinkedIn account."
            )

        scopes = {s.lower() for s in parse_oauth_scopes(account.get("scopes"))}
        if scopes:
            if is_org:
                if not scopes.intersection({"w_organization_social", "rw_organization_admin"}):
                    errors.append(
                        "LinkedIn organization page publishing requires Community Management API approval (w_organization_social) and admin role on the organization."
                    )
                org_role = str((account.get("metadata") or {}).get("org_role") or "").upper().strip()
                if org_role and org_role not in {
                    "ADMINISTRATOR",
                    "CONTENT_ADMINISTRATOR",
                    "DIRECT_SPONSORED_CONTENT_POSTER",
                }:
                    errors.append(
                        "LinkedIn organization page publishing requires an authorized Page admin or content poster role."
                    )
            elif "w_member_social" not in scopes:
                errors.append(
                    "Personal LinkedIn profile publishing requires the w_member_social permission. Reconnect LinkedIn to grant it."
                )
        ctype = str(variant.get("content_type") or "").lower().strip()
        if ctype == "story":
            errors.append("Story format is not supported by the official LinkedIn API.")
        caption = (variant.get("caption") or "").strip()
        hashtags = variant.get("hashtags") or []
        combined = caption
        if hashtags:
            tag_str = " ".join(h if str(h).startswith("#") else f"#{h}" for h in hashtags)
            if tag_str not in combined:
                combined = f"{combined}\n\n{tag_str}".strip()
        if len(combined) > self.capabilities.max_text_length:
            errors.append(
                f"Text with hashtags exceeds LinkedIn limit ({len(combined)}/{self.capabilities.max_text_length} characters)."
            )
        images = [m for m in media_items if m.get("media_type") == MediaType.IMAGE]
        videos = [m for m in media_items if m.get("media_type") == MediaType.VIDEO]
        if images and videos:
            errors.append("LinkedIn posts cannot mix images and videos in a single post.")
        link_url = (variant.get("link_url") or "").strip()
        if link_url and not (link_url.startswith("http://") or link_url.startswith("https://")):
            errors.append("LinkedIn link attachment must be a valid http:// or https:// URL.")
        if not media_items and not caption and not hashtags and not link_url:
            errors.append("LinkedIn posts require text, link, or media.")
        if (
            account.get("account_type") == AccountType.LINKEDIN_ORGANIZATION.value
            and (variant.get("visibility") or "PUBLIC").upper() == "CONNECTIONS"
        ):
            warnings.append(
                "LinkedIn Organization Pages always publish with PUBLIC visibility."
            )
        return errors, warnings

    def _wait_for_asset_ready_sync(
        self,
        *,
        client: httpx.Client,
        access_token: str,
        resource_path: str,
        asset_urn: str,
        max_polls: int = 12,
    ) -> None:
        encoded = quote(asset_urn, safe="")
        for attempt in range(max_polls):
            resp = client.get(
                f"https://api.linkedin.com/rest/{resource_path}/{encoded}",
                headers=self._rest_headers(access_token),
            )
            if resp.status_code != 200:
                return
            status = str(resp.json().get("status") or "").upper()
            if status in ("AVAILABLE", "READY", ""):
                return
            if status in ("PROCESSING_FAILED", "FAILED", "CLIENT_ERROR"):
                raise ExternalProviderException(
                    message=f"LinkedIn media processing failed ({status}).",
                    details={"urn": asset_urn, "status": status},
                )
            if attempt < max_polls - 1:
                time.sleep(min(2.5, 0.5 + attempt * 0.4))

    def upload_media_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        media_items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if not media_items:
            return []
        owner_urn = account["platform_account_id"]
        uploaded: list[dict[str, Any]] = []
        with httpx.Client(timeout=120.0) as client:
            for item in media_items:
                mtype = item.get("media_type")
                is_video = mtype == MediaType.VIDEO
                is_document = mtype == MediaType.DOCUMENT
                if is_video:
                    endpoint = "https://api.linkedin.com/rest/videos?action=initializeUpload"
                elif is_document:
                    endpoint = "https://api.linkedin.com/rest/documents?action=initializeUpload"
                else:
                    endpoint = "https://api.linkedin.com/rest/images?action=initializeUpload"

                init_body: dict[str, Any] = {"initializeUploadRequest": {"owner": owner_urn}}
                if is_video:
                    init_body["initializeUploadRequest"]["fileSizeBytes"] = int(
                        item.get("file_size_bytes", 1024)
                    )
                    init_body["initializeUploadRequest"]["uploadCaptions"] = False
                    init_body["initializeUploadRequest"]["uploadThumbnail"] = False
                init_resp = client.post(
                    endpoint, headers=self._rest_headers(access_token), json=init_body
                )
                if init_resp.status_code >= 400:
                    raise ExternalProviderException(
                        message="LinkedIn media upload initialization failed.",
                        details={"status": init_resp.status_code},
                    )
                val = init_resp.json().get("value", {})
                if is_video:
                    asset_urn = val.get("video")
                elif is_document:
                    asset_urn = val.get("document")
                else:
                    asset_urn = val.get("image")

                if item.get("download_url"):
                    media_bytes_resp = client.get(item["download_url"])
                    media_bytes_resp.raise_for_status()
                    raw_bytes = media_bytes_resp.content

                    if is_video:
                        raw_instructions = val.get("uploadInstructions")
                        instructions: list[dict[str, Any]] = (
                            list(raw_instructions) if isinstance(raw_instructions, list) else []
                        )
                        if not instructions and isinstance(val.get("uploadUrl"), str):
                            instructions = [
                                {
                                    "uploadUrl": str(val["uploadUrl"]),
                                    "firstByte": 0,
                                    "lastByte": len(raw_bytes) - 1,
                                }
                            ]
                        uploaded_part_ids: list[str] = []
                        for instr in instructions:
                            part_url = instr.get("uploadUrl")
                            if not isinstance(part_url, str) or not part_url:
                                continue
                            first_b = int(instr.get("firstByte", 0))
                            last_b = int(instr.get("lastByte", max(0, len(raw_bytes) - 1)))
                            chunk = raw_bytes[first_b : last_b + 1] if raw_bytes else b""
                            put_resp = client.put(
                                part_url,
                                content=chunk,
                                headers={"Content-Type": "application/octet-stream"},
                            )
                            if put_resp.status_code >= 400:
                                raise ExternalProviderException(
                                    message="LinkedIn video chunk upload failed.",
                                    details={"status": put_resp.status_code},
                                )
                            etag = (put_resp.headers.get("etag") or put_resp.headers.get("ETag") or "").strip('"')
                            if etag:
                                uploaded_part_ids.append(etag)
                        fin_resp = client.post(
                            "https://api.linkedin.com/rest/videos?action=finalizeUpload",
                            headers=self._rest_headers(access_token),
                            json={
                                "finalizeUploadRequest": {
                                    "video": asset_urn,
                                    "uploadToken": val.get("uploadToken", ""),
                                    "uploadedPartIds": uploaded_part_ids,
                                }
                            },
                        )
                        if fin_resp.status_code >= 400:
                            raise ExternalProviderException(
                                message="LinkedIn video upload finalization failed.",
                                details={"status": fin_resp.status_code},
                            )
                        if asset_urn:
                            self._wait_for_asset_ready_sync(
                                client=client,
                                access_token=access_token,
                                resource_path="videos",
                                asset_urn=str(asset_urn),
                            )
                    else:
                        upload_url = val.get("uploadUrl")
                        if isinstance(upload_url, str) and upload_url:
                            put_resp = client.put(
                                upload_url,
                                content=raw_bytes,
                                headers={"Content-Type": item.get("mime_type", "application/octet-stream")},
                            )
                            if put_resp.status_code >= 400:
                                raise ExternalProviderException(
                                    message="LinkedIn media binary upload failed.",
                                    details={"status": put_resp.status_code},
                                )
                            if is_document and asset_urn:
                                self._wait_for_asset_ready_sync(
                                    client=client,
                                    access_token=access_token,
                                    resource_path="documents",
                                    asset_urn=str(asset_urn),
                                )

                uploaded.append({**item, "linkedin_asset_urn": asset_urn})
        return uploaded

    def publish_post_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        snapshot: dict[str, Any],
        uploaded_media: list[dict[str, Any]],
    ) -> PublishOutcome:
        author_urn, is_org = resolve_linkedin_author_urn(account)
        if not author_urn:
            return PublishOutcome(
                success=False,
                http_status=400,
                retryable=False,
                error_code="LINKEDIN_INVALID_AUTHOR_URN",
                error_message="LinkedIn author URN is invalid (must be urn:li:person:{id} or urn:li:organization:{id}). Reconnect your LinkedIn account.",
            )
        caption = (snapshot.get("caption") or "").strip()
        hashtags = snapshot.get("hashtags") or []
        if hashtags:
            tag_str = " ".join(h if h.startswith("#") else f"#{h}" for h in hashtags)
            if tag_str not in caption:
                caption = f"{caption}\n\n{tag_str}".strip()
        visibility = str(snapshot.get("visibility") or "PUBLIC").upper()
        if is_org or visibility not in ("PUBLIC", "CONNECTIONS"):
            visibility = "PUBLIC"

        body: dict[str, Any] = {
            "author": author_urn,
            "commentary": caption,
            "visibility": visibility,
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": bool(snapshot.get("disable_reshare", False)),
        }
        media_alt_texts = snapshot.get("media_alt_texts") or {}
        single_alt = snapshot.get("alt_text")
        if len(uploaded_media) == 1 and uploaded_media[0].get("linkedin_asset_urn"):
            item = uploaded_media[0]
            media_block: dict[str, Any] = {"id": item["linkedin_asset_urn"]}
            item_alt = media_alt_texts.get(str(item.get("id"))) or single_alt
            if item_alt and item.get("media_type") == MediaType.IMAGE:
                media_block["altText"] = str(item_alt)[:300]
            if snapshot.get("title") and item.get("media_type") in (MediaType.VIDEO, MediaType.DOCUMENT):
                media_block["title"] = str(snapshot["title"])[:200]
            elif item.get("media_type") == MediaType.DOCUMENT and item.get("filename"):
                media_block["title"] = str(item["filename"])[:200]
            body["content"] = {"media": media_block}
        elif len(uploaded_media) > 1:
            images = []
            for m in uploaded_media:
                if not m.get("linkedin_asset_urn") or m.get("media_type") != MediaType.IMAGE:
                    continue
                entry: dict[str, Any] = {"id": m["linkedin_asset_urn"]}
                item_alt = media_alt_texts.get(str(m.get("id")))
                if item_alt:
                    entry["altText"] = str(item_alt)[:300]
                images.append(entry)
            if images:
                body["content"] = {"multiImage": {"images": images}}
        elif snapshot.get("link_url"):
            article_block: dict[str, Any] = {"source": str(snapshot["link_url"]).strip()}
            if snapshot.get("title"):
                article_block["title"] = str(snapshot["title"])[:200]
            body["content"] = {"article": article_block}

        try:
            with httpx.Client(timeout=20.0) as client:
                resp = client.post(
                    "https://api.linkedin.com/rest/posts",
                    headers=self._rest_headers(access_token),
                    json=body,
                )
        except (httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
            return PublishOutcome(
                success=False,
                ambiguous=True,
                error_code="PROVIDER_RESPONSE_LOST",
                error_message=f"LinkedIn publish timed out: {exc}",
            )
        except httpx.RequestError as exc:
            return PublishOutcome(
                success=False,
                retryable=True,
                error_code="NETWORK_ERROR",
                error_message=f"Network error contacting LinkedIn: {exc}",
            )

        if resp.status_code == 429 or resp.status_code >= 500:
            return PublishOutcome(
                success=False,
                http_status=resp.status_code,
                retryable=True,
                retry_after_seconds=self._extract_retry_after(resp),
                error_code="LINKEDIN_TRANSIENT_ERROR",
                error_message=f"LinkedIn transient error ({resp.status_code}).",
            )
        if resp.status_code >= 400:
            return PublishOutcome(
                success=False,
                http_status=resp.status_code,
                retryable=False,
                error_code="LINKEDIN_PUBLISH_REJECTED",
                error_message=resp.text[:300],
            )

        post_urn = resp.headers.get("x-restli-id") or resp.headers.get("X-RestLi-Id") or ""
        return PublishOutcome(
            success=True,
            external_post_id=post_urn,
            external_post_url=(
                f"https://www.linkedin.com/feed/update/{quote(post_urn, safe='')}"
                if post_urn
                else None
            ),
            http_status=resp.status_code,
            provider_request_id=resp.headers.get("x-li-uuid"),
        )

    def fetch_post_status_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
    ) -> dict[str, Any]:
        encoded = quote(external_post_id, safe="")
        try:
            with httpx.Client(timeout=12.0) as client:
                resp = client.get(
                    f"https://api.linkedin.com/rest/posts/{encoded}",
                    headers=self._rest_headers(access_token),
                )
        except httpx.RequestError as exc:
            return {
                "supported": True,
                "exists": None,
                "state": "synchronization_failed",
                "error_code": "NETWORK_ERROR",
                "reason": f"Network error verifying LinkedIn post: {exc}",
            }

        if resp.status_code == 200:
            lifecycle = str(resp.json().get("lifecycleState") or "").upper()
            if lifecycle == "DELETED":
                return {
                    "supported": True,
                    "exists": False,
                    "state": "deleted_externally",
                    "lifecycleState": lifecycle,
                    "reason": "LinkedIn post lifecycleState is DELETED.",
                }
            return {
                "supported": True,
                "exists": True,
                "state": "published",
                "lifecycleState": lifecycle or None,
            }
        if resp.status_code in (404, 410):
            return {
                "supported": True,
                "exists": False,
                "state": "deleted_externally",
                "reason": "LinkedIn post returned 404/410 and appears deleted.",
            }
        if resp.status_code == 401:
            return {
                "supported": True,
                "exists": None,
                "state": "account_disconnected",
                "error_code": "LINKEDIN_TOKEN_EXPIRED",
                "reason": "LinkedIn access token expired. Reconnect your account.",
            }
        if resp.status_code == 403:
            return {
                "supported": True,
                "exists": None,
                "state": "status_unavailable",
                "provider_status": "status_unavailable",
                "error_code": "LINKEDIN_STATUS_UNAVAILABLE",
                "reason": (
                    "Status Unavailable — LinkedIn live post verification requires r_member_social read permission "
                    "(w_member_social only supports publishing and deletion). Published status preserved."
                ),
            }
        return {
            "supported": True,
            "exists": None,
            "state": "synchronization_failed",
            "http_status": resp.status_code,
            "reason": f"LinkedIn API returned HTTP {resp.status_code}.",
        }

    def delete_post_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
        post_format: str | None = None,
    ) -> dict[str, Any]:
        encoded = quote(external_post_id, safe="")
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.delete(
                    f"https://api.linkedin.com/rest/posts/{encoded}",
                    headers=self._rest_headers(access_token),
                )
        except httpx.RequestError as exc:
            return {
                "supported": True,
                "success": False,
                "error_code": "NETWORK_ERROR",
                "message": f"Network error contacting LinkedIn while deleting post: {exc}",
            }

        if resp.status_code in (200, 204):
            return {"supported": True, "success": True, "http_status": resp.status_code}
        if resp.status_code in (404, 410):
            return {
                "supported": True,
                "success": False,
                "already_deleted": True,
                "error_code": "PUBLICATION_NOT_FOUND",
                "message": "LinkedIn post no longer exists or was already deleted.",
            }
        if resp.status_code == 401:
            return {
                "supported": True,
                "success": False,
                "error_code": "LINKEDIN_TOKEN_EXPIRED",
                "message": "LinkedIn access token expired. Reconnect your account before deleting.",
            }
        if resp.status_code == 403:
            return {
                "supported": True,
                "success": False,
                "error_code": "LINKEDIN_PERMISSION_DENIED",
                "permission_required": ["w_member_social", "w_organization_social"],
                "message": "LinkedIn deletion denied (missing write permission or post ownership).",
            }
        return {
            "supported": True,
            "success": False,
            "error_code": "LINKEDIN_DELETE_FAILED",
            "message": f"LinkedIn deletion failed ({resp.status_code}): {resp.text[:240]}",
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
        api_ver = getattr(self.settings, "LINKEDIN_API_VERSION", "") or "202601"
        author_urn = str(account.get("platform_account_id") or "").strip()
        is_org = (
            account.get("account_type") == AccountType.LINKEDIN_ORGANIZATION.value
            or author_urn.startswith("urn:li:organization:")
        ) and not author_urn.startswith("urn:li:person:")
        granted_scopes = [str(s).strip() for s in (account.get("scopes") or []) if str(s).strip()]
        scope_set = set(granted_scopes)
        if not is_org:
            has_member_analytics = (
                "r_member_postAnalytics" in scope_set
                or bool(getattr(self.settings, "LINKEDIN_ENABLE_MEMBER_ANALYTICS", False))
            )
            if not has_member_analytics:
                perm_msg = (
                    "Personal profile post analytics are not available with w_member_social alone; "
                    "member post insights require approved LinkedIn Member Analytics (r_member_postAnalytics). "
                    "After portal approval, enable LINKEDIN_ENABLE_MEMBER_ANALYTICS=true and reconnect LinkedIn."
                )
                return AnalyticsOutcome(
                    supported=False,
                    error_code="LINKEDIN_PERSONAL_ANALYTICS_RESTRICTED",
                    permission_required=["r_member_postAnalytics"],
                    verified_scopes=granted_scopes,
                    preserve_cached_on_failure=True,
                    unsupported_reason=perm_msg,
                    metric_availability={
                        "impressions": {"status": "permission_required", "reason": perm_msg, "source_metric": "IMPRESSION"},
                        "reach": {"status": "permission_required", "reason": perm_msg, "source_metric": "MEMBERS_REACHED"},
                        "likes": {"status": "permission_required", "reason": perm_msg, "source_metric": "REACTION"},
                        "comments": {"status": "permission_required", "reason": perm_msg, "source_metric": "COMMENT"},
                        "shares": {"status": "permission_required", "reason": perm_msg, "source_metric": "RESHARE"},
                        "clicks": {"status": "permission_required", "reason": perm_msg, "source_metric": "LINK_CLICKS"},
                        "saves": {"status": "permission_required", "reason": perm_msg, "source_metric": "POST_SAVE"},
                    },
                    data_source="linkedin_rest_api",
                    provider_api_version=api_ver,
                )

            if not str(external_post_id or "").startswith(("urn:li:share:", "urn:li:ugcPost:")):
                return AnalyticsOutcome(
                    supported=False,
                    error_code="LINKEDIN_INVALID_POST_URN",
                    verified_scopes=granted_scopes,
                    preserve_cached_on_failure=True,
                    unsupported_reason="LinkedIn Member Post Analytics requires a valid urn:li:share or urn:li:ugcPost URN.",
                    data_source="linkedin_rest_api",
                    provider_api_version=api_ver,
                )

            query_types = (
                ("IMPRESSION", True),
                ("MEMBERS_REACHED", True),
                ("REACTION", True),
                ("COMMENT", True),
                ("RESHARE", True),
                ("LINK_CLICKS", False),
                ("POST_SAVE", False),
            )
            counts: dict[str, int | None] = {}
            daily_by_day: dict[str, dict[str, Any]] = {}
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    for qt, is_core in query_types:
                        m_resp = await client.get(
                            "https://api.linkedin.com/rest/memberCreatorPostAnalytics",
                            params={
                                "q": "entity",
                                "entity": external_post_id,
                                "queryType": qt,
                                "aggregation": "TOTAL",
                            },
                            headers=self._rest_headers(access_token),
                        )
                        if m_resp.status_code == 401:
                            return AnalyticsOutcome(
                                supported=False,
                                error_code="LINKEDIN_TOKEN_EXPIRED",
                                preserve_cached_on_failure=True,
                                unsupported_reason="LinkedIn access token expired. Reconnect your account.",
                                data_source="linkedin_rest_api",
                                provider_api_version=api_ver,
                            )
                        if m_resp.status_code == 403 and is_core:
                            return AnalyticsOutcome(
                                supported=False,
                                error_code="LINKEDIN_PERMISSION_REQUIRED",
                                permission_required=["r_member_postAnalytics"],
                                verified_scopes=granted_scopes,
                                preserve_cached_on_failure=True,
                                unsupported_reason=(
                                    "LinkedIn Member Post Analytics permission (r_member_postAnalytics) was denied or not yet granted. "
                                    "Approve Member Post Analytics in the LinkedIn Developer Portal, set LINKEDIN_ENABLE_MEMBER_ANALYTICS=true, and reconnect LinkedIn."
                                ),
                                data_source="linkedin_rest_api",
                                provider_api_version=api_ver,
                            )
                        if (m_resp.status_code == 429 or m_resp.status_code >= 500) and is_core and not counts:
                            return AnalyticsOutcome(
                                supported=False,
                                error_code="LINKEDIN_TRANSIENT_ERROR",
                                temporary_failure=True,
                                preserve_cached_on_failure=True,
                                unsupported_reason=f"Temporary LinkedIn Member Analytics API error ({m_resp.status_code}).",
                                data_source="linkedin_rest_api",
                                provider_api_version=api_ver,
                            )
                        if m_resp.status_code == 200:
                            elems = (m_resp.json() or {}).get("elements") or []
                            if elems:
                                total_val = sum(
                                    int(el["count"])
                                    for el in elems
                                    if isinstance(el, dict) and isinstance(el.get("count"), int)
                                )
                                counts[qt] = total_val
                            else:
                                counts[qt] = None

                    # Daily historical breakdown (optional if supported)
                    for d_qt, d_field in (
                        ("IMPRESSION", "views"),
                        ("REACTION", "likes"),
                        ("COMMENT", "comments"),
                        ("RESHARE", "shares"),
                    ):
                        d_resp = await client.get(
                            "https://api.linkedin.com/rest/memberCreatorPostAnalytics",
                            params={
                                "q": "entity",
                                "entity": external_post_id,
                                "queryType": d_qt,
                                "aggregation": "DAILY",
                            },
                            headers=self._rest_headers(access_token),
                        )
                        if d_resp.status_code != 200:
                            continue
                        for el in (d_resp.json() or {}).get("elements") or []:
                            if not isinstance(el, dict):
                                continue
                            dr = (el.get("dateRange") or {}).get("start") or {}
                            if isinstance(dr.get("year"), int) and isinstance(dr.get("month"), int) and isinstance(dr.get("day"), int):
                                day_key = f"{dr['year']:04d}-{dr['month']:02d}-{dr['day']:02d}"
                                row_d = daily_by_day.setdefault(day_key, {"day": day_key})
                                if isinstance(el.get("count"), int):
                                    row_d[d_field] = int(row_d.get(d_field) or 0) + int(el["count"])
            except httpx.RequestError as exc:
                return AnalyticsOutcome(
                    supported=False,
                    error_code="NETWORK_ERROR",
                    temporary_failure=True,
                    preserve_cached_on_failure=True,
                    unsupported_reason=f"Network error contacting LinkedIn Member Analytics: {exc}",
                    data_source="linkedin_rest_api",
                    provider_api_version=api_ver,
                )

            impressions = counts.get("IMPRESSION")
            reach = counts.get("MEMBERS_REACHED")
            likes = counts.get("REACTION")
            comments = counts.get("COMMENT")
            shares = counts.get("RESHARE")
            clicks = counts.get("LINK_CLICKS")
            saves = counts.get("POST_SAVE")
            eng_pairs = [
                ("likes", likes),
                ("comments", comments),
                ("shares", shares),
                ("clicks", clicks),
                ("saves", saves),
            ]
            included = [k for k, v in eng_pairs if isinstance(v, int)]
            missing_eng = [k for k, v in eng_pairs if not isinstance(v, int)]
            engagement = sum(v for _, v in eng_pairs if isinstance(v, int)) if included else None
            avail_map = {
                "impressions": {"status": "available" if impressions is not None else "unavailable", "source_metric": "IMPRESSION"},
                "reach": {"status": "available" if reach is not None else "unavailable", "source_metric": "MEMBERS_REACHED"},
                "likes": {"status": "available" if likes is not None else "unavailable", "source_metric": "REACTION"},
                "comments": {"status": "available" if comments is not None else "unavailable", "source_metric": "COMMENT"},
                "shares": {"status": "available" if shares is not None else "unavailable", "source_metric": "RESHARE"},
                "clicks": {"status": "available" if clicks is not None else "unavailable", "source_metric": "LINK_CLICKS"},
                "saves": {"status": "available" if saves is not None else "unavailable", "source_metric": "POST_SAVE"},
            }
            return AnalyticsOutcome(
                supported=True,
                likes=likes,
                comments=comments,
                shares=shares,
                reposts=shares,
                clicks=clicks,
                saves=saves,
                impressions=impressions,
                views=impressions,
                reach=reach,
                engagement=engagement,
                total_interactions=engagement,
                interactions_is_calculated=bool(included and missing_eng),
                interactions_included_metrics=included,
                daily_metrics=[daily_by_day[k] for k in sorted(daily_by_day)],
                verified_scopes=granted_scopes,
                metric_availability=avail_map,
                data_source="linkedin_rest_api",
                provider_api_version=api_ver,
            )
        org_urn = account["platform_account_id"]
        urn_param_key = "ugcPosts[0]" if str(external_post_id).startswith("urn:li:ugcPost:") else "shares[0]"
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(
                    "https://api.linkedin.com/rest/organizationalEntityShareStatistics",
                    params={
                        "q": "organizationalEntity",
                        "organizationalEntity": org_urn,
                        urn_param_key: external_post_id,
                    },
                    headers=self._rest_headers(access_token),
                )
        except httpx.RequestError as exc:
            return AnalyticsOutcome(
                supported=False,
                error_code="NETWORK_ERROR",
                unsupported_reason=f"Network error contacting LinkedIn Analytics: {exc}",
                temporary_failure=True,
                preserve_cached_on_failure=True,
                data_source="linkedin_rest_api",
                provider_api_version=api_ver,
            )
        if resp.status_code == 401:
            return AnalyticsOutcome(
                supported=False,
                error_code="LINKEDIN_TOKEN_EXPIRED",
                unsupported_reason="LinkedIn access token expired. Reconnect your organization page.",
                preserve_cached_on_failure=True,
                data_source="linkedin_rest_api",
                provider_api_version=api_ver,
            )
        if resp.status_code == 403:
            return AnalyticsOutcome(
                supported=False,
                error_code="LINKEDIN_PERMISSION_REQUIRED",
                permission_required=["r_organization_social"],
                unsupported_reason="LinkedIn organization share statistics require Community Management API analytics scope.",
                preserve_cached_on_failure=True,
                data_source="linkedin_rest_api",
                provider_api_version=api_ver,
            )
        if resp.status_code == 429 or resp.status_code >= 500:
            return AnalyticsOutcome(
                supported=False,
                error_code="LINKEDIN_TRANSIENT_ERROR",
                unsupported_reason=f"Temporary LinkedIn API error ({resp.status_code}).",
                temporary_failure=True,
                preserve_cached_on_failure=True,
                data_source="linkedin_rest_api",
                provider_api_version=api_ver,
            )
        if resp.status_code >= 400:
            return AnalyticsOutcome(
                supported=False,
                unsupported_reason=f"LinkedIn share statistics returned status {resp.status_code}.",
                preserve_cached_on_failure=True,
                data_source="linkedin_rest_api",
                provider_api_version=api_ver,
            )
        elements = resp.json().get("elements", [])
        if not elements:
            return AnalyticsOutcome(
                supported=True,
                metric_availability={
                    "impressions": {"status": "unavailable", "reason": "No statistics returned yet."},
                    "likes": {"status": "unavailable", "reason": "No statistics returned yet."},
                    "comments": {"status": "unavailable", "reason": "No statistics returned yet."},
                    "shares": {"status": "unavailable", "reason": "No statistics returned yet."},
                    "clicks": {"status": "unavailable", "reason": "No statistics returned yet."},
                },
                data_source="linkedin_rest_api",
                provider_api_version=api_ver,
            )
        stats = elements[0].get("totalShareStatistics", {})
        impressions = stats.get("impressionCount")
        reach = stats.get("uniqueImpressionsCount")
        likes = stats.get("likeCount")
        comments = stats.get("commentCount")
        shares = stats.get("shareCount")
        reposts = stats.get("repostCount") if stats.get("repostCount") is not None else shares
        clicks = stats.get("clickCount")
        eng_pairs = [("likes", likes), ("comments", comments), ("shares", shares), ("clicks", clicks)]
        included = [k for k, v in eng_pairs if isinstance(v, int)]
        missing_eng = [k for k, v in eng_pairs if not isinstance(v, int)]
        engagement = sum(v for _, v in eng_pairs if isinstance(v, int)) if included else None
        return AnalyticsOutcome(
            supported=True,
            likes=likes,
            comments=comments,
            shares=shares,
            reposts=reposts,
            clicks=clicks,
            impressions=impressions,
            views=impressions,
            reach=reach,
            engagement=engagement,
            total_interactions=engagement,
            interactions_is_calculated=bool(included and missing_eng),
            interactions_included_metrics=included,
            metric_availability={
                "likes": {"status": "available" if likes is not None else "unavailable"},
                "comments": {"status": "available" if comments is not None else "unavailable"},
                "shares": {"status": "available" if shares is not None else "unavailable"},
                "reposts": {"status": "available" if reposts is not None else "unavailable"},
                "clicks": {"status": "available" if clicks is not None else "unavailable"},
                "impressions": {"status": "available" if impressions is not None else "unavailable"},
                "reach": {"status": "available" if reach is not None else "unavailable"},
                "saves": {"status": "unsupported", "reason": "Saves metric is not exposed by LinkedIn share statistics."},
            },
            data_source="linkedin_rest_api",
            provider_api_version=api_ver,
        )
