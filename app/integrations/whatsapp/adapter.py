import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

import httpx
from app.core.constants import ErrorCode
from app.core.exceptions import ExternalProviderException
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
    parse_meta_graph_error,
)
from app.utils.time import utc_now

logger = get_logger(__name__)

_E164_RE = re.compile(r"^\+[1-9]\d{6,14}$")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def normalize_e164_phone(raw: str | None) -> str | None:
    """Normalize an international phone number to E.164 (+[country][number]) or return None if invalid."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = re.sub(r"[\s\-().]", "", raw.strip())
    if not cleaned:
        return None
    if not cleaned.startswith("+"):
        if cleaned.isdigit() and 7 <= len(cleaned) <= 15 and not cleaned.startswith("0"):
            cleaned = f"+{cleaned}"
        else:
            return None
    return cleaned if _E164_RE.match(cleaned) else None


def mask_phone_number(raw: str | None) -> str:
    """Return a privacy-masked phone string preserving country prefix and last 4 digits."""
    if not raw:
        return "Hidden"
    cleaned = re.sub(r"[\s\-().]", "", str(raw).strip())
    if len(cleaned) <= 4:
        return "****"
    prefix = cleaned[:3] if cleaned.startswith("+") else cleaned[:2]
    suffix = cleaned[-4:]
    stars = "*" * max(4, len(cleaned) - len(prefix) - len(suffix))
    return f"{prefix} {stars}{suffix}"


class WhatsAppAdapter(BaseSocialAdapter):
    """Official Meta WhatsApp Business Cloud API adapter (opt-in template/business messaging only)."""

    platform = SocialPlatform.WHATSAPP

    def _graph_url(self, path: str) -> str:
        ver = self.settings.META_GRAPH_VERSION or "v22.0"
        return f"https://graph.facebook.com/{ver}/{path.lstrip('/')}"

    def is_configured(self) -> bool:
        ok, _ = self.settings.validate_platform_config(self.platform.value)
        return ok

    def _ensure_oauth_configured(self) -> None:
        if not self.settings.whatsapp_oauth_configured:
            raise ExternalProviderException(
                message=(
                    "WhatsApp Embedded Signup OAuth requires WHATSAPP_APP_ID and WHATSAPP_APP_SECRET. "
                    "For Cloud API testing with a user token, use POST /api/v1/connections/whatsapp/connect."
                ),
                code=ErrorCode.PROVIDER_UNCONFIGURED,
                status_code=503,
            )

    def _redact(self, text: str) -> str:
        cleaned = text or ""
        for secret in (self.settings.WHATSAPP_ACCESS_TOKEN, self.settings.WHATSAPP_APP_SECRET):
            if secret and secret.strip():
                cleaned = cleaned.replace(secret.strip(), "[REDACTED]")
        return re.sub(r"EAA[A-Za-z0-9]{16,}", "[REDACTED_TOKEN]", cleaned)

    def get_authorization_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        code_challenge: str | None = None,
    ) -> str:
        self._ensure_oauth_configured()
        ver = self.settings.META_GRAPH_VERSION or "v22.0"
        params: dict[str, str] = {
            "client_id": self.settings.WHATSAPP_APP_ID,
            "redirect_uri": redirect_uri,
            "state": state,
            "response_type": "code",
        }
        config_id = (getattr(self.settings, "WHATSAPP_CONFIG_ID", "") or "").strip()
        if config_id:
            params["config_id"] = config_id
            params["override_default_response_type"] = "true"
            params["display"] = "popup"
        else:
            params["scope"] = "whatsapp_business_messaging,whatsapp_business_management"
        return f"https://www.facebook.com/{ver}/dialog/oauth?{urlencode(params)}"

    async def exchange_authorization_code(
        self,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str | None = None,
    ) -> OAuthTokenBundle:
        self._ensure_oauth_configured()
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                self._graph_url("oauth/access_token"),
                params={
                    "client_id": self.settings.WHATSAPP_APP_ID,
                    "client_secret": self.settings.WHATSAPP_APP_SECRET,
                    "redirect_uri": redirect_uri,
                    "code": code,
                },
            )
            if resp.status_code >= 400:
                raise ExternalProviderException(
                    message="WhatsApp Business OAuth token exchange failed.",
                    details={"status": resp.status_code},
                )
            data = resp.json()
        expires_in = int(data.get("expires_in", 5184000))
        return OAuthTokenBundle(
            access_token=data["access_token"],
            expires_at=utc_now() + timedelta(seconds=expires_in),
            scopes=["whatsapp_business_messaging", "whatsapp_business_management"],
        )

    async def fetch_account_profile(self, access_token: str) -> SocialProfileCandidate:
        accounts = await self.fetch_available_accounts(access_token)
        if not accounts:
            raise ExternalProviderException(
                message="No WhatsApp Business phone number found on this Meta Business account."
            )
        return accounts[0]

    async def fetch_available_accounts(self, access_token: str) -> list[SocialProfileCandidate]:
        candidates: list[SocialProfileCandidate] = []
        async with httpx.AsyncClient(timeout=15.0) as client:
            biz_resp = await client.get(
                self._graph_url("me/businesses"),
                params={
                    "fields": "id,name,owned_whatsapp_business_accounts{id,name}",
                    "access_token": access_token,
                },
            )
            if biz_resp.status_code >= 400:
                raise ExternalProviderException(
                    message="Failed to fetch WhatsApp Business accounts."
                )
            for biz in biz_resp.json().get("data", []):
                wabas = biz.get("owned_whatsapp_business_accounts", {}).get("data", [])
                for waba in wabas:
                    pn_resp = await client.get(
                        self._graph_url(f"{waba['id']}/phone_numbers"),
                        params={
                            "fields": "id,display_phone_number,verified_name",
                            "access_token": access_token,
                        },
                    )
                    if pn_resp.status_code != 200:
                        continue
                    for pn in pn_resp.json().get("data", []):
                        candidates.append(
                            SocialProfileCandidate(
                                platform_account_id=str(pn["id"]),
                                account_type=AccountType.WHATSAPP_BUSINESS,
                                username=str(pn.get("display_phone_number") or pn["id"]),
                                display_name=str(
                                    pn.get("verified_name")
                                    or pn.get("display_phone_number")
                                    or pn["id"]
                                ),
                                metadata={"waba_id": waba["id"], "business_id": biz["id"]},
                            )
                        )
        return candidates

    async def fetch_granted_scopes(self, access_token: str) -> list[str] | None:
        if not self.settings.whatsapp_oauth_configured:
            return None
        try:
            app_token = f"{self.settings.WHATSAPP_APP_ID}|{self.settings.WHATSAPP_APP_SECRET}"
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(
                    self._graph_url("debug_token"),
                    params={"input_token": access_token, "access_token": app_token},
                )
            if resp.status_code != 200:
                return None
            data = resp.json().get("data") or {}
            scopes = data.get("scopes") or []
            return [str(s) for s in scopes if s] or None
        except Exception:
            return None

    async def fetch_message_templates(
        self,
        *,
        access_token: str,
        waba_id: str,
    ) -> list[dict[str, Any]]:
        """Fetch WhatsApp Business message templates and approval statuses from Meta Graph API."""
        if not waba_id or not access_token:
            return []
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                self._graph_url(f"{waba_id}/message_templates"),
                params={
                    "fields": "id,name,status,language,category,components",
                    "limit": 100,
                },
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if resp.status_code >= 400:
                _, _, mapped_code, msg = parse_meta_graph_error(resp)
                raise ExternalProviderException(
                    message=self._redact(msg),
                    code=mapped_code,
                    status_code=400 if resp.status_code < 500 else 502,
                )
            rows = resp.json().get("data", []) or []
        return [
            {
                "id": str(row.get("id") or ""),
                "name": str(row.get("name") or ""),
                "status": str(row.get("status") or "UNKNOWN"),
                "language": str(row.get("language") or "en_US"),
                "category": str(row.get("category") or ""),
                "components": row.get("components") or [],
            }
            for row in rows
            if row.get("name")
        ]

    async def validate_cloud_api(
        self,
        *,
        access_token: str | None = None,
        phone_number_id: str | None = None,
        waba_id: str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Validate Cloud API credentials against Meta Graph API without exposing secret tokens."""
        token = (access_token or self.settings.WHATSAPP_ACCESS_TOKEN or "").strip()
        phone_id = (phone_number_id or self.settings.WHATSAPP_PHONE_NUMBER_ID or "").strip()
        biz_id = (waba_id or self.settings.WHATSAPP_BUSINESS_ACCOUNT_ID or "").strip()
        if not token or not phone_id:
            return False, {
                "error_code": ErrorCode.PROVIDER_UNCONFIGURED,
                "message": "WhatsApp Cloud API access_token and phone_number_id are required.",
            }
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                phone_resp = await client.get(
                    self._graph_url(phone_id),
                    params={
                        "fields": "id,verified_name,display_phone_number,quality_rating,code_verification_status",
                    },
                    headers={"Authorization": f"Bearer {token}"},
                )
                if phone_resp.status_code >= 400:
                    graph_code, _, mapped_code, msg = parse_meta_graph_error(phone_resp)
                    return False, {
                        "error_code": mapped_code,
                        "graph_code": graph_code,
                        "http_status": phone_resp.status_code,
                        "message": self._redact(msg),
                    }
                phone_data = phone_resp.json()
                info: dict[str, Any] = {
                    "phone_number_id": str(phone_data.get("id") or phone_id),
                    "verified_name": phone_data.get("verified_name"),
                    "display_phone_number": phone_data.get("display_phone_number"),
                    "quality_rating": phone_data.get("quality_rating"),
                    "code_verification_status": phone_data.get("code_verification_status"),
                }
                if biz_id:
                    waba_resp = await client.get(
                        self._graph_url(biz_id),
                        params={"fields": "id,name,currency,timezone_id"},
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    if waba_resp.status_code == 200:
                        waba_data = waba_resp.json()
                        info["waba_id"] = str(waba_data.get("id") or biz_id)
                        info["waba_name"] = waba_data.get("name")
                if self.settings.whatsapp_oauth_configured:
                    app_tok = f"{self.settings.WHATSAPP_APP_ID}|{self.settings.WHATSAPP_APP_SECRET}"
                    dbg_resp = await client.get(
                        self._graph_url("debug_token"),
                        params={"input_token": token, "access_token": app_tok},
                    )
                    if dbg_resp.status_code == 200:
                        dbg = dbg_resp.json().get("data") or {}
                        if dbg.get("scopes"):
                            info["granted_permissions"] = [str(s) for s in dbg["scopes"] if s]
                        if dbg.get("expires_at"):
                            try:
                                exp_ts = int(dbg["expires_at"])
                                if exp_ts > 0:
                                    info["token_expires_at"] = datetime.fromtimestamp(
                                        exp_ts, tz=utc_now().tzinfo
                                    ).isoformat()
                            except (TypeError, ValueError):
                                pass
                return True, info
        except httpx.RequestError as exc:
            return False, {"error_code": "NETWORK_ERROR", "message": f"Network error: {self._redact(str(exc))}"}

    async def validate_connection(
        self, access_token: str, account: dict[str, Any]
    ) -> tuple[bool, str | None]:
        phone_id = str(account.get("platform_account_id") or "")
        waba_id = str((account.get("metadata") or {}).get("waba_id") or "") or None
        ok, details = await self.validate_cloud_api(
            access_token=access_token, phone_number_id=phone_id, waba_id=waba_id
        )
        if ok:
            return True, None
        return False, str(details.get("message") or "WhatsApp Cloud API validation failed.")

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
        if ctype in ("story", "reel"):
            errors.append(
                "WhatsApp personal Status and Reels are not supported via the official Cloud API."
            )

        raw_recipient = (variant.get("recipient_phone") or "").strip()
        if not raw_recipient:
            errors.append(
                "WhatsApp Cloud API requires an opted-in recipient phone number in international E.164 format (e.g., +919876543210)."
            )
        elif normalize_e164_phone(raw_recipient) is None:
            errors.append(
                "Invalid recipient phone number format. Use international E.164 format (e.g., +919876543210)."
            )

        caption = (variant.get("caption") or "").strip()
        template_name = (variant.get("template_name") or "").strip()
        p_settings = dict(variant.get("platform_settings") or {})
        tpl_status = str(p_settings.get("template_status") or "").upper().strip()
        if template_name and tpl_status and tpl_status != "APPROVED":
            errors.append(
                f"WhatsApp template '{template_name}' has status '{tpl_status}'. Only APPROVED templates can be sent."
            )

        if not template_name and not caption and not media_items:
            errors.append(
                "WhatsApp message requires message text, supported media, or an approved template."
            )
        if media_items and len(caption) > 1024:
            errors.append(
                f"WhatsApp media caption exceeds 1024 characters ({len(caption)}/1024)."
            )
        if len(media_items) > 1:
            errors.append("WhatsApp Cloud API sends 1 media attachment per message.")

        for item in media_items:
            mtype = item.get("media_type")
            size = int(item.get("file_size_bytes") or 0)
            if mtype == MediaType.IMAGE and size > 5 * 1024 * 1024:
                errors.append("WhatsApp Cloud API image attachments cannot exceed 5 MB.")
            elif mtype == MediaType.VIDEO and size > 16 * 1024 * 1024:
                errors.append("WhatsApp Cloud API video attachments cannot exceed 16 MB.")
            elif mtype == MediaType.AUDIO and size > 16 * 1024 * 1024:
                errors.append("WhatsApp Cloud API audio attachments cannot exceed 16 MB.")
            elif mtype == MediaType.DOCUMENT and size > 100 * 1024 * 1024:
                errors.append("WhatsApp Cloud API document attachments cannot exceed 100 MB.")

        consent_ok = bool(
            variant.get("whatsapp_consent_confirmed")
            or p_settings.get("whatsapp_consent_confirmed")
        )
        window_ok = bool(
            variant.get("whatsapp_window_confirmed")
            or p_settings.get("whatsapp_window_confirmed")
        )
        if p_settings.get("enforce_compliance_flags") and not consent_ok:
            errors.append("Confirm recipient opt-in consent before sending a WhatsApp Business message.")
        elif not consent_ok:
            warnings.append(
                "Confirm that the recipient has opted in to receive WhatsApp Business messages."
            )
        if not template_name:
            if p_settings.get("enforce_compliance_flags") and not window_ok:
                errors.append(
                    "Free-form messages are only permitted within an active 24-hour customer service window; otherwise select an approved template."
                )
            elif not window_ok:
                warnings.append(
                    "Outside the 24-hour customer service window, Meta requires an approved template message."
                )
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
        phone_number_id = str(account.get("platform_account_id") or "")
        if not phone_number_id:
            return media_items
        uploaded: list[dict[str, Any]] = []
        for item in media_items[:1]:
            url = str(item.get("download_url") or "")
            # If the R2 presigned URL is already public HTTPS and it's a standard image/video,
            # Cloud API supports `link` directly; otherwise upload binary to /{phone_number_id}/media.
            if self.is_public_media_url(url) and item.get("media_type") in (
                MediaType.IMAGE,
                MediaType.VIDEO,
            ):
                uploaded.append(item)
                continue
            if not url:
                uploaded.append(item)
                continue
            try:
                with httpx.Client(timeout=45.0) as client:
                    dl_resp = client.get(url)
                    dl_resp.raise_for_status()
                    filename = str(item.get("filename") or "attachment")
                    mime = str(item.get("mime_type") or "application/octet-stream")
                    up_resp = client.post(
                        self._graph_url(f"{phone_number_id}/media"),
                        headers={"Authorization": f"Bearer {access_token}"},
                        data={"messaging_product": "whatsapp", "type": mime},
                        files={"file": (filename, dl_resp.content, mime)},
                    )
                if up_resp.status_code < 400:
                    wa_media_id = up_resp.json().get("id")
                    if wa_media_id:
                        uploaded.append({**item, "whatsapp_media_id": str(wa_media_id)})
                        continue
            except Exception as exc:
                logger.debug("whatsapp_media_preupload_skipped", error=str(exc))
            uploaded.append(item)
        return uploaded

    def build_manual_share_data(self, *, snapshot: dict[str, Any], reason: str) -> dict[str, Any]:
        base = super().build_manual_share_data(snapshot=snapshot, reason=reason)
        caption = (snapshot.get("caption") or "").strip()
        base["whatsapp_share_url"] = f"https://wa.me/?text={quote(caption)}"
        return base

    def publish_post_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        snapshot: dict[str, Any],
        uploaded_media: list[dict[str, Any]],
    ) -> PublishOutcome:
        raw_recipient = snapshot.get("recipient_phone")
        if not raw_recipient:
            return PublishOutcome(
                success=False,
                error_code="UNSUPPORTED_OPERATION",
                error_message=(
                    "WhatsApp personal Status publishing is unsupported; Cloud API requires an opted-in recipient_phone."
                ),
                manual_share_data=self.build_manual_share_data(
                    snapshot=snapshot,
                    reason="No opted-in recipient_phone specified for WhatsApp Business Cloud API.",
                ),
            )
        recipient = normalize_e164_phone(str(raw_recipient))
        if not recipient:
            return PublishOutcome(
                success=False,
                retryable=False,
                error_code="INVALID_RECIPIENT_PHONE",
                error_message="Recipient phone number must be in valid international E.164 format (e.g., +919876543210).",
            )

        phone_number_id = str(account["platform_account_id"])
        waba_id = str((account.get("metadata") or {}).get("waba_id") or "")
        caption = (snapshot.get("caption") or "").strip()
        template_name = (snapshot.get("template_name") or "").strip()

        body: dict[str, Any]
        msg_type = "text"
        if template_name:
            msg_type = "template"
            lang_code = str(snapshot.get("template_language") or "en_US")
            tpl_obj: dict[str, Any] = {
                "name": template_name,
                "language": {"code": lang_code},
            }
            if isinstance(snapshot.get("template_components"), list) and snapshot["template_components"]:
                tpl_obj["components"] = snapshot["template_components"]
            body = {
                "messaging_product": "whatsapp",
                "to": recipient,
                "type": "template",
                "template": tpl_obj,
            }
        elif uploaded_media:
            item = uploaded_media[0]
            wa_media_id = item.get("whatsapp_media_id")
            media_url = str(item.get("download_url") or "")
            if not wa_media_id and not self.is_public_media_url(media_url):
                return build_public_media_url_failure("WhatsApp")
            media_ref: dict[str, Any] = {"id": wa_media_id} if wa_media_id else {"link": media_url}
            mtype = item.get("media_type")
            if mtype == MediaType.VIDEO:
                msg_type = "video"
                if caption:
                    media_ref["caption"] = caption[:1024]
                body = {
                    "messaging_product": "whatsapp",
                    "to": recipient,
                    "type": "video",
                    "video": media_ref,
                }
            elif mtype == MediaType.DOCUMENT:
                msg_type = "document"
                media_ref["filename"] = str(item.get("filename") or "document.pdf")
                if caption:
                    media_ref["caption"] = caption[:1024]
                body = {
                    "messaging_product": "whatsapp",
                    "to": recipient,
                    "type": "document",
                    "document": media_ref,
                }
            elif mtype == MediaType.AUDIO:
                msg_type = "audio"
                body = {
                    "messaging_product": "whatsapp",
                    "to": recipient,
                    "type": "audio",
                    "audio": media_ref,
                }
            else:
                msg_type = "image"
                if caption:
                    media_ref["caption"] = caption[:1024]
                body = {
                    "messaging_product": "whatsapp",
                    "to": recipient,
                    "type": "image",
                    "image": media_ref,
                }
        else:
            has_url = bool(_URL_RE.search(caption))
            body = {
                "messaging_product": "whatsapp",
                "to": recipient,
                "type": "text",
                "text": {"preview_url": has_url, "body": caption[:4096]},
            }

        try:
            with httpx.Client(timeout=20.0) as client:
                resp = client.post(
                    self._graph_url(f"{phone_number_id}/messages"),
                    headers={"Authorization": f"Bearer {access_token}"},
                    json=body,
                )
        except (httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
            return PublishOutcome(
                success=False,
                ambiguous=True,
                error_code="PROVIDER_RESPONSE_LOST",
                error_message=f"WhatsApp Cloud API timed out: {self._redact(str(exc))}",
            )
        except httpx.RequestError as exc:
            return PublishOutcome(
                success=False,
                retryable=True,
                error_code="NETWORK_ERROR",
                error_message=f"Network error contacting WhatsApp Cloud API: {self._redact(str(exc))}",
            )

        if resp.status_code >= 400:
            return build_meta_failure_outcome(
                resp=resp,
                platform_prefix="WHATSAPP",
                retry_after_seconds=self._extract_retry_after(resp),
            )

        msgs = resp.json().get("messages", [])
        msg_id = str(msgs[0]["id"]) if msgs else ""
        return PublishOutcome(
            success=True,
            external_post_id=msg_id,
            external_post_url=None,
            http_status=resp.status_code,
            status_message="Accepted by WhatsApp Cloud API (awaiting delivery webhook).",
            extra={
                "whatsapp_message_status": "accepted",
                "whatsapp_message_type": msg_type,
                "whatsapp_recipient_masked": mask_phone_number(recipient),
                "whatsapp_phone_number_id": phone_number_id,
                "whatsapp_waba_id": waba_id or None,
                "whatsapp_template_name": template_name or None,
                "provider_ids": {
                    "wamid": msg_id,
                    "phone_number_id": phone_number_id,
                    "waba_id": waba_id or None,
                },
            },
        )

    async def fetch_analytics(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
        post_format: str | None = None,
        published_at: datetime | None = None,
    ) -> AnalyticsOutcome:
        return AnalyticsOutcome(
            supported=False,
            unsupported_reason="WhatsApp Business message engagement metrics are not exposed as public post metrics.",
        )
