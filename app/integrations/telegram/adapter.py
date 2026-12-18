import html
import json
import re
from datetime import datetime
from typing import Any

import httpx

from app.core.exceptions import (
    ExternalProviderException,
    ForbiddenException,
    UnsupportedFeatureException,
    ValidationException,
)
from app.enums.media import MediaType
from app.enums.social import AccountType, SocialPlatform
from app.integrations.base import (
    AnalyticsOutcome,
    BaseSocialAdapter,
    OAuthTokenBundle,
    PublishOutcome,
    SocialProfileCandidate,
)

_CHAT_ID_RE = re.compile(r"^(?:-?\d{4,20}|@[A-Za-z][A-Za-z0-9_]{3,63})$")


class TelegramAdapter(BaseSocialAdapter):
    """Official Telegram Bot API adapter with per-user destination ownership verification."""

    platform = SocialPlatform.TELEGRAM

    def is_configured(self) -> bool:
        ok, _ = self.settings.validate_platform_config(self.platform.value)
        return ok

    def _sanitize_error(self, text: str) -> str:
        token = (self.settings.TELEGRAM_BOT_TOKEN or "").strip()
        cleaned = text or ""
        if token:
            cleaned = cleaned.replace(token, "[REDACTED]")
        return re.sub(r"bot[0-9]{5,}:[A-Za-z0-9_-]+", "bot[REDACTED]", cleaned)

    def _api_url(self, method: str) -> str:
        self.ensure_configured()
        base = self.settings.TELEGRAM_API_BASE_URL.rstrip("/")
        token = self.settings.TELEGRAM_BOT_TOKEN.strip()
        return f"{base}/bot{token}/{method}"

    @staticmethod
    def normalize_chat_id(raw_chat_id: str) -> str:
        cleaned = (raw_chat_id or "").strip()
        if not cleaned:
            raise ValidationException(message="Telegram chat_id or @channel_username is required.")
        if not cleaned.startswith("@") and not cleaned.lstrip("-").isdigit():
            cleaned = f"@{cleaned}"
        if not _CHAT_ID_RE.match(cleaned):
            raise ValidationException(
                message="Invalid Telegram chat_id format. Use numeric ID (-100...) or @channel_username."
            )
        return cleaned

    def get_authorization_url(
        self,
        *,
        state: str,
        redirect_uri: str,
        code_challenge: str | None = None,
    ) -> str:
        raise UnsupportedFeatureException(
            message=(
                "Telegram uses Bot API destination verification instead of browser OAuth redirects. "
                "Call POST /api/v1/connections/telegram/challenge and POST /api/v1/connections/telegram/connect."
            )
        )

    async def exchange_authorization_code(
        self,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str | None = None,
    ) -> OAuthTokenBundle:
        raise UnsupportedFeatureException(
            message="Telegram does not use OAuth authorization codes."
        )

    async def refresh_access_token(self, refresh_token: str) -> OAuthTokenBundle:
        raise UnsupportedFeatureException(
            message="Telegram Bot API does not issue OAuth refresh tokens."
        )

    async def fetch_account_profile(self, access_token: str) -> SocialProfileCandidate:
        raise UnsupportedFeatureException(
            message="Use verify_and_inspect_destination with a user-owned chat_id for Telegram."
        )

    async def fetch_available_accounts(self, access_token: str) -> list[SocialProfileCandidate]:
        return []

    async def _call_async(
        self,
        method: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        request_timeout: float = 15.0,
    ) -> dict[str, Any]:
        url = self._api_url(method)
        try:
            async with httpx.AsyncClient(timeout=request_timeout) as client:
                if json_body is not None:
                    resp = await client.post(url, json=json_body)
                else:
                    resp = await client.get(url, params=params)
        except httpx.RequestError as exc:
            raise ExternalProviderException(
                message=f"Failed to contact Telegram Bot API: {self._sanitize_error(str(exc))}",
                details={"method": method},
            ) from exc

        try:
            payload = resp.json()
        except ValueError:
            payload = {"ok": False, "description": resp.text[:300]}

        if resp.status_code >= 400 or not payload.get("ok"):
            desc = self._sanitize_error(str(payload.get("description") or resp.text[:250]))
            err_code = payload.get("error_code") or resp.status_code
            raise ExternalProviderException(
                message=f"Telegram API {method} failed ({err_code}): {desc}",
                status_code=502 if resp.status_code >= 500 else 400,
                details={"method": method, "telegram_error_code": err_code, "description": desc},
            )
        result = payload.get("result")
        return result if isinstance(result, dict) else {"result": result}

    def _call_sync(
        self,
        method: str,
        *,
        json_body: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        request_timeout: float = 30.0,
    ) -> tuple[int, dict[str, Any], int | None]:
        url = self._api_url(method)
        with httpx.Client(timeout=request_timeout) as client:
            if files is not None:
                resp = client.post(url, data=data or {}, files=files)
            else:
                resp = client.post(url, json=json_body or {})
        try:
            raw = resp.json()
            payload = dict(raw) if isinstance(raw, dict) else {"result": raw}
        except ValueError:
            payload = {"ok": False, "description": self._sanitize_error(resp.text[:300])}
        return resp.status_code, payload, self._extract_retry_after(resp)

    async def get_me(self) -> dict[str, Any]:
        return await self._call_async("getMe")

    def get_me_sync(self) -> dict[str, Any]:
        status_code, payload, _ = self._call_sync("getMe")
        if status_code >= 400 or not payload.get("ok"):
            desc = self._sanitize_error(str(payload.get("description") or "Invalid Telegram bot token"))
            raise ExternalProviderException(
                message=f"Telegram getMe failed: {desc}",
                status_code=502 if status_code >= 500 else 400,
            )
        return dict(payload.get("result") or {})

    async def get_chat(self, chat_id: str) -> dict[str, Any]:
        return await self._call_async("getChat", params={"chat_id": chat_id})

    async def get_chat_member(self, chat_id: str, user_id: int | str) -> dict[str, Any]:
        return await self._call_async(
            "getChatMember", params={"chat_id": chat_id, "user_id": user_id}
        )

    @staticmethod
    def _escape_markdown_v2(text: str) -> str:
        special = r"_*[]()~`>#+-=|{}.!"
        return re.sub(f"([{re.escape(special)}])", r"\\\1", text)

    @staticmethod
    def _format_telegram_text(text: str, parse_mode: str | None) -> tuple[str, str | None]:
        """Safely escape user-generated content for Telegram HTML or MarkdownV2 parse modes."""
        mode = (parse_mode or "").strip()
        if not mode or mode.lower() == "plain":
            return text, None
        if mode.upper() == "HTML":
            # Escape raw HTML while allowing explicitly paired safe formatting tags
            escaped = html.escape(text, quote=False)
            for tag in ("b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "code", "pre", "blockquote"):
                escaped = re.sub(
                    rf"&lt;({tag})&gt;(.*?)&lt;/\1&gt;",
                    rf"<\1>\2</\1>",
                    escaped,
                    flags=re.IGNORECASE | re.DOTALL,
                )
            escaped = re.sub(
                r"&lt;a\s+href=(?:&quot;|&#x27;|[\"'])?(https?://[^\s\"'&<>]+)(?:&quot;|&#x27;|[\"'])?&gt;(.*?)&lt;/a&gt;",
                r'<a href="\1">\2</a>',
                escaped,
                flags=re.IGNORECASE | re.DOTALL,
            )
            return escaped, "HTML"
        if mode == "MarkdownV2":
            return TelegramAdapter._escape_markdown_v2(text), "MarkdownV2"
        return text, None

    async def get_webhook_info(self) -> dict[str, Any]:
        return await self._call_async("getWebhookInfo")

    async def set_webhook(
        self,
        *,
        url: str,
        secret_token: str | None = None,
        allowed_updates: list[str] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "url": url,
            "allowed_updates": allowed_updates
            or [
                "message",
                "edited_message",
                "channel_post",
                "edited_channel_post",
                "my_chat_member",
                "message_reaction",
                "message_reaction_count",
            ],
        }
        if secret_token:
            body["secret_token"] = secret_token
        return await self._call_async("setWebhook", json_body=body)

    async def fetch_chat_avatar_bytes(self, file_id: str) -> tuple[bytes, str] | None:
        if not file_id:
            return None
        file_info = await self._call_async("getFile", params={"file_id": file_id})
        file_path = str(file_info.get("file_path") or "")
        if not file_path:
            return None
        self.ensure_configured()
        base = self.settings.TELEGRAM_API_BASE_URL.rstrip("/")
        token = self.settings.TELEGRAM_BOT_TOKEN.strip()
        dl_url = f"{base}/file/bot{token}/{file_path.lstrip('/')}"
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(dl_url)
            if resp.status_code >= 400:
                return None
            ct = resp.headers.get("content-type", "image/jpeg")
            return resp.content, ct

    async def _verify_ownership_challenge(
        self,
        *,
        chat: dict[str, Any],
        verification_code: str,
        cached_texts: list[str] | None = None,
    ) -> bool:
        """Check whether the user proved control of the chat via pinned/description text, webhook cache, or getUpdates."""
        desc_text = str(chat.get("description") or "")
        pinned = chat.get("pinned_message")
        pinned_text = ""
        if isinstance(pinned, dict):
            pinned_text = str(pinned.get("text") or pinned.get("caption") or "")
        if verification_code in desc_text or verification_code in pinned_text:
            return True
        if cached_texts and any(verification_code in txt for txt in cached_texts):
            return True

        target_id = str(chat.get("id"))
        try:
            updates_payload = await self._call_async(
                "getUpdates",
                params={
                    "limit": 100,
                    "allowed_updates": '["message","channel_post","edited_message","edited_channel_post"]',
                },
            )
        except ExternalProviderException as exc:
            # Webhook active returns 409; pinned message/description or webhook-cached updates allowed
            if exc.details and exc.details.get("telegram_error_code") == 409:
                raise ValidationException(
                    message=(
                        "Telegram polling is disabled because a bot webhook is active. "
                        "Post the verification code in the chat (captured by webhook) or place it temporarily in the channel description/pinned message."
                    )
                ) from exc
            raise

        updates = updates_payload.get("result", [])
        if not isinstance(updates, list):
            return False

        for upd in updates:
            if not isinstance(upd, dict):
                continue
            for msg_key in ("channel_post", "message", "edited_channel_post", "edited_message"):
                msg = upd.get(msg_key)
                if not isinstance(msg, dict):
                    continue
                msg_chat = msg.get("chat") or {}
                if str(msg_chat.get("id")) != target_id:
                    continue
                text = str(msg.get("text") or msg.get("caption") or "")
                if verification_code in text:
                    return True
        return False

    async def verify_and_inspect_destination(
        self,
        *,
        chat_id: str,
        verification_code: str | None = None,
        cached_texts: list[str] | None = None,
    ) -> SocialProfileCandidate:
        """Inspect target channel/group/private bot chat, confirm bot permissions, and verify ownership challenge."""
        normalized_chat = self.normalize_chat_id(chat_id)
        bot_info = await self.get_me()
        bot_id = bot_info.get("id")
        if not bot_id:
            raise ExternalProviderException(message="Telegram getMe did not return a valid bot ID.")

        chat = await self.get_chat(normalized_chat)
        chat_type = str(chat.get("type") or "")
        if chat_type not in ("channel", "group", "supergroup", "private"):
            raise ValidationException(
                message="Only Telegram channels, groups, supergroups, or initiated private bot chats can be connected."
            )

        canonical_id = str(chat["id"])
        member_status = "private_chat"
        granted_perms: list[str] = []
        if chat_type == "private":
            granted_perms = ["can_send_messages"]
        else:
            member = await self.get_chat_member(canonical_id, bot_id)
            member_status = str(member.get("status") or "")
            if member_status in ("left", "kicked"):
                raise ForbiddenException(
                    message="The SocialSphere Telegram bot is not a member of this channel/group."
                )

            if chat_type == "channel":
                can_post = member_status == "creator" or (
                    member_status == "administrator" and bool(member.get("can_post_messages"))
                )
                if not can_post:
                    raise ForbiddenException(
                        message=(
                            "The Telegram bot must be added as an Administrator with 'Post Messages' "
                            "permission in the target channel."
                        )
                    )
            else:
                can_send_in_group = member_status in ("creator", "administrator") or (
                    member_status == "member"
                    and bool((chat.get("permissions") or {}).get("can_send_messages", True))
                )
                if not can_send_in_group:
                    raise ForbiddenException(
                        message="The Telegram bot does not have permission to send messages in this group."
                    )

            granted_perms = sorted(
                k for k, v in member.items() if k.startswith("can_") and v is True
            )
            if chat_type == "channel" and "can_post_messages" not in granted_perms and member_status == "creator":
                granted_perms.append("can_post_messages")

        if verification_code is not None:
            proved = await self._verify_ownership_challenge(
                chat=chat,
                verification_code=verification_code,
                cached_texts=cached_texts,
            )
            if not proved:
                raise ForbiddenException(
                    message=(
                        "Telegram destination ownership could not be verified. Post the exact verification code "
                        "in the target chat/channel (or place it in the pinned message/description) and retry."
                    )
                )

        if chat_type == "channel":
            account_type = AccountType.TELEGRAM_CHANNEL
        elif chat_type == "private":
            account_type = AccountType.TELEGRAM_PRIVATE
        else:
            account_type = AccountType.TELEGRAM_GROUP

        username = str(chat.get("username") or canonical_id)
        display_name = str(
            chat.get("title")
            or " ".join(p for p in (chat.get("first_name"), chat.get("last_name")) if p).strip()
            or username
        )
        photo_obj = chat.get("photo") or {}
        photo_file_id = photo_obj.get("small_file_id") if isinstance(photo_obj, dict) else None
        return SocialProfileCandidate(
            platform_account_id=canonical_id,
            account_type=account_type,
            username=username,
            display_name=display_name,
            profile_image_url=None,
            metadata={
                "chat_type": chat_type,
                "chat_username": chat.get("username"),
                "bot_id": bot_id,
                "bot_username": bot_info.get("username"),
                "bot_status": member_status,
                "permissions": granted_perms,
                "photo_file_id": photo_file_id,
            },
        )

    async def validate_connection(
        self, access_token: str, account: dict[str, Any]
    ) -> tuple[bool, str | None]:
        if not self.is_configured():
            return False, "TELEGRAM_BOT_TOKEN is not configured."
        chat_id = str(account.get("platform_account_id") or "")
        if not chat_id:
            return False, "Missing Telegram chat_id."
        try:
            await self.verify_and_inspect_destination(chat_id=chat_id, verification_code=None)
            return True, None
        except Exception as exc:
            return False, self._sanitize_error(str(exc))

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
                f"{ctype.title()} format is not supported by the official Telegram Bot API."
            )
        caption = (variant.get("caption") or "").strip()
        if not caption and not media_items:
            errors.append("Telegram posts require text or at least one media file.")
        if media_items and len(caption) > 1024:
            errors.append(
                f"Telegram media caption exceeds 1024 characters (currently {len(caption)})."
            )
        docs = [m for m in media_items if m.get("media_type") == MediaType.DOCUMENT]
        audios = [m for m in media_items if m.get("media_type") == MediaType.AUDIO]
        av = [m for m in media_items if m.get("media_type") in (MediaType.IMAGE, MediaType.VIDEO)]
        if (docs or audios) and av:
            errors.append(
                "Telegram cannot mix documents or audio with photos/videos in the same album."
            )
        if len(media_items) > 10:
            errors.append("Telegram media albums support at most 10 items.")
        for item in media_items:
            mtype = item.get("media_type")
            size = int(item.get("file_size_bytes") or 0)
            if mtype == MediaType.IMAGE and size > 10 * 1024 * 1024:
                errors.append("Telegram photo uploads cannot exceed 10 MB.")
            elif size > 50 * 1024 * 1024:
                errors.append("Telegram Bot API file uploads cannot exceed 50 MB.")
        return errors, warnings

    def upload_media_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        media_items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        return media_items

    def _build_telegram_post_url(
        self, *, account: dict[str, Any], message_id: str | int | None
    ) -> str | None:
        if message_id is None:
            return None
        metadata = account.get("metadata") or {}
        chat_username = metadata.get("chat_username")
        if chat_username:
            return f"https://t.me/{str(chat_username).lstrip('@')}/{message_id}"
        chat_id = str(account.get("platform_account_id") or "")
        if chat_id.startswith("-100") and len(chat_id) > 4:
            return f"https://t.me/c/{chat_id[4:]}/{message_id}"
        return None

    def publish_post_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        snapshot: dict[str, Any],
        uploaded_media: list[dict[str, Any]],
    ) -> PublishOutcome:
        chat_id = str(account.get("platform_account_id") or "")
        caption = (snapshot.get("caption") or "").strip()
        hashtags = snapshot.get("hashtags") or []
        if hashtags:
            tag_str = " ".join(h if h.startswith("#") else f"#{h}" for h in hashtags)
            if tag_str not in caption:
                caption = f"{caption}\n\n{tag_str}".strip()

        parse_mode_pref = snapshot.get("parse_mode") or (snapshot.get("platform_settings") or {}).get("parse_mode")
        formatted_text, active_parse_mode = self._format_telegram_text(caption, parse_mode_pref)

        media = uploaded_media or snapshot.get("media") or []
        try:
            if not media:
                msg_body: dict[str, Any] = {"chat_id": chat_id, "text": formatted_text}
                if active_parse_mode:
                    msg_body["parse_mode"] = active_parse_mode
                status_code, payload, retry_after = self._call_sync(
                    "sendMessage",
                    json_body=msg_body,
                )
            elif len(media) > 1 and all(
                m.get("media_type") in (MediaType.IMAGE, MediaType.VIDEO) for m in media
            ):
                media_group: list[dict[str, Any]] = []
                multipart_files: dict[str, Any] = {}
                all_public = all(
                    self.is_public_media_url(str(m.get("download_url") or ""))
                    for m in media[:10]
                )
                for idx, item in enumerate(media[:10]):
                    url = str(item.get("download_url") or "")
                    if not url:
                        return PublishOutcome(
                            success=False,
                            retryable=False,
                            error_code="MEDIA_NOT_READY",
                            error_message="Media download URL is missing for album item.",
                        )
                    is_vid = item.get("media_type") == MediaType.VIDEO
                    entry_type = "video" if is_vid else "photo"
                    if all_public:
                        media_ref = url
                    else:
                        part_name = f"part_{idx}"
                        with httpx.Client(timeout=30.0) as dl_client:
                            dl_resp = dl_client.get(url)
                            dl_resp.raise_for_status()
                        fname = str(item.get("filename") or f"item_{idx}.{'mp4' if is_vid else 'jpg'}")
                        mime = str(item.get("mime_type") or ("video/mp4" if is_vid else "image/jpeg"))
                        multipart_files[part_name] = (fname, dl_resp.content, mime)
                        media_ref = f"attach://{part_name}"

                    entry: dict[str, Any] = {"type": entry_type, "media": media_ref}
                    if idx == 0 and formatted_text:
                        entry["caption"] = formatted_text[:1024]
                        if active_parse_mode:
                            entry["parse_mode"] = active_parse_mode
                    media_group.append(entry)

                if multipart_files:
                    status_code, payload, retry_after = self._call_sync(
                        "sendMediaGroup",
                        data={"chat_id": chat_id, "media": json.dumps(media_group)},
                        files=multipart_files,
                    )
                else:
                    status_code, payload, retry_after = self._call_sync(
                        "sendMediaGroup",
                        json_body={"chat_id": chat_id, "media": media_group},
                    )
            else:
                item = media[0]
                mtype = item.get("media_type")
                mime_lower = str(item.get("mime_type") or "").lower()
                is_gif = mime_lower == "image/gif" or str(snapshot.get("content_type") or "").lower() == "animation"
                if mtype == MediaType.DOCUMENT:
                    method, field, default_ext, default_mime = "sendDocument", "document", "pdf", "application/pdf"
                elif mtype == MediaType.AUDIO:
                    method, field, default_ext, default_mime = "sendAudio", "audio", "mp3", "audio/mpeg"
                elif is_gif:
                    method, field, default_ext, default_mime = "sendAnimation", "animation", "gif", "image/gif"
                elif mtype == MediaType.VIDEO:
                    method, field, default_ext, default_mime = "sendVideo", "video", "mp4", "video/mp4"
                else:
                    method, field, default_ext, default_mime = "sendPhoto", "photo", "jpg", "image/jpeg"

                url = str(item.get("download_url") or "")
                if self.is_public_media_url(url):
                    body: dict[str, Any] = {"chat_id": chat_id, field: url}
                    if formatted_text:
                        body["caption"] = formatted_text[:1024]
                        if active_parse_mode:
                            body["parse_mode"] = active_parse_mode
                    if method == "sendVideo":
                        body["supports_streaming"] = True
                    status_code, payload, retry_after = self._call_sync(method, json_body=body)
                elif url:
                    with httpx.Client(timeout=30.0) as dl_client:
                        dl_resp = dl_client.get(url)
                        dl_resp.raise_for_status()
                    filename = str(item.get("filename") or f"media.{default_ext}")
                    mime = str(item.get("mime_type") or default_mime)
                    form_data: dict[str, Any] = {"chat_id": chat_id}
                    if formatted_text:
                        form_data["caption"] = formatted_text[:1024]
                        if active_parse_mode:
                            form_data["parse_mode"] = active_parse_mode
                    if method == "sendVideo":
                        form_data["supports_streaming"] = "true"
                    status_code, payload, retry_after = self._call_sync(
                        method,
                        data=form_data,
                        files={field: (filename, dl_resp.content, mime)},
                    )
                else:
                    return PublishOutcome(
                        success=False,
                        retryable=False,
                        error_code="MEDIA_NOT_READY",
                        error_message="Media download URL is missing.",
                    )
        except (httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
            return PublishOutcome(
                success=False,
                ambiguous=True,
                error_code="PROVIDER_RESPONSE_LOST",
                error_message=f"Telegram request timed out: {self._sanitize_error(str(exc))}",
            )
        except httpx.RequestError as exc:
            return PublishOutcome(
                success=False,
                retryable=True,
                error_code="NETWORK_ERROR",
                error_message=f"Telegram network error: {self._sanitize_error(str(exc))}",
            )

        if status_code == 429 or status_code >= 500:
            tg_retry = (payload.get("parameters") or {}).get("retry_after")
            retry_secs = int(tg_retry) if tg_retry is not None else retry_after
            return PublishOutcome(
                success=False,
                http_status=status_code,
                retryable=True,
                retry_after_seconds=retry_secs,
                error_code="TELEGRAM_RATE_LIMITED" if status_code == 429 else "TELEGRAM_SERVER_ERROR",
                error_message=self._sanitize_error(
                    str(payload.get("description") or f"Telegram transient error ({status_code})")
                ),
            )

        if status_code >= 400 or not payload.get("ok"):
            desc = self._sanitize_error(
                str(payload.get("description") or "Telegram rejected the request.")
            )
            err_code = "TELEGRAM_PUBLISH_REJECTED"
            if status_code == 401:
                err_code = "TELEGRAM_INVALID_BOT_TOKEN"
            elif status_code == 403 or "not enough rights" in desc.lower():
                err_code = "TELEGRAM_PERMISSION_DENIED"
            return PublishOutcome(
                success=False,
                http_status=status_code,
                retryable=False,
                error_code=err_code,
                error_message=desc,
            )

        result = payload.get("result")
        message_ids: list[str] = []
        if isinstance(result, list) and result:
            message_ids = [str(m["message_id"]) for m in result if isinstance(m, dict) and m.get("message_id") is not None]
            msg_id = result[0].get("message_id")
        elif isinstance(result, dict):
            msg_id = result.get("message_id")
            if msg_id is not None:
                message_ids = [str(msg_id)]
        else:
            msg_id = None

        return PublishOutcome(
            success=True,
            external_post_id=str(msg_id) if msg_id is not None else None,
            external_post_url=self._build_telegram_post_url(account=account, message_id=msg_id),
            http_status=status_code,
            extra={
                "provider_ids": {
                    "chat_id": chat_id,
                    "message_ids": message_ids,
                }
            },
        )

    def delete_post_sync(
        self,
        *,
        access_token: str,
        account: dict[str, Any],
        external_post_id: str,
        post_format: str | None = None,
        provider_ids: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Delete single or album Telegram messages via official Bot API deleteMessage."""
        chat_id = str((provider_ids or {}).get("chat_id") or account.get("platform_account_id") or "")
        if not chat_id:
            return {
                "supported": True,
                "success": False,
                "error_code": "MISSING_CHAT_ID",
                "message": "Telegram chat_id is missing.",
            }
        raw_ids = (provider_ids or {}).get("message_ids")
        msg_ids: list[int] = []
        if isinstance(raw_ids, list) and raw_ids:
            for mid in raw_ids:
                try:
                    msg_ids.append(int(mid))
                except (TypeError, ValueError):
                    pass
        if not msg_ids:
            try:
                msg_ids = [int(external_post_id)]
            except (TypeError, ValueError):
                return {
                    "supported": True,
                    "success": False,
                    "error_code": "INVALID_MESSAGE_ID",
                    "message": "Invalid Telegram message ID.",
                }

        deleted_count = 0
        already_gone_count = 0
        for mid in msg_ids:
            try:
                status_code, payload, _ = self._call_sync(
                    "deleteMessage",
                    json_body={"chat_id": chat_id, "message_id": mid},
                )
            except httpx.RequestError as exc:
                return {
                    "supported": True,
                    "success": False,
                    "error_code": "NETWORK_ERROR",
                    "message": f"Network error contacting Telegram: {self._sanitize_error(str(exc))}",
                }
            if status_code < 400 and payload.get("ok"):
                deleted_count += 1
                continue
            desc = self._sanitize_error(str(payload.get("description") or "Telegram rejected deletion."))
            lower = desc.lower()
            if "message to delete not found" in lower:
                already_gone_count += 1
                continue
            if "can't be deleted" in lower or "message can't be deleted" in lower:
                return {
                    "supported": True,
                    "success": False,
                    "error_code": "TELEGRAM_DELETE_WINDOW_EXPIRED",
                    "message": "Telegram only allows bots to delete messages within 48 hours of sending (unless bot is channel/supergroup admin with delete rights).",
                }
            if "not enough rights" in lower or status_code == 403:
                return {
                    "supported": True,
                    "success": False,
                    "error_code": "TELEGRAM_PERMISSION_DENIED",
                    "message": "Telegram bot lacks delete_messages permission in this chat.",
                }
            return {
                "supported": True,
                "success": False,
                "error_code": "TELEGRAM_DELETE_FAILED",
                "message": desc,
            }

        if deleted_count == 0 and already_gone_count == len(msg_ids):
            return {
                "supported": True,
                "success": False,
                "already_deleted": True,
                "error_code": "PUBLICATION_NOT_FOUND",
                "message": "Telegram message was already deleted.",
            }
        return {
            "supported": True,
            "success": True,
            "deleted_count": deleted_count,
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
        return AnalyticsOutcome(
            supported=False,
            unsupported_reason="Telegram Bot API does not expose post view/engagement analytics for bots.",
        )
