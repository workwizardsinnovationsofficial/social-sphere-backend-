import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.constants import ErrorCode
from app.core.database import Collections
from app.core.exceptions import UnauthorizedException
from app.core.logging import get_logger
from app.core.redis import RedisManager
from app.dependencies import get_db, get_redis
from app.enums.post import PublicationStatus
from app.enums.social import AccountType, ConnectionStatus
from app.enums.webhook import WebhookProvider
from app.integrations.whatsapp.adapter import mask_phone_number
from app.repositories.misc_repository import WebhookEventRepository
from app.schemas.common import ok_response
from app.utils.time import utc_now

logger = get_logger(__name__)

_WA_STATUS_RANK = {
    "queued": 0,
    "sending": 1,
    "accepted": 2,
    "sent": 3,
    "delivered": 4,
    "read": 5,
    "failed": 99,
}


def _parse_unix_ts(raw_ts: Any, fallback: datetime) -> datetime:
    try:
        if raw_ts is not None:
            return datetime.fromtimestamp(int(raw_ts), tz=UTC)
    except (TypeError, ValueError, OSError):
        pass
    return fallback

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])


def _verify_meta_signature(raw_body: bytes, signature_header: str | None, app_secret: str) -> bool:
    if not app_secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = (
        "sha256=" + hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    )
    return hmac.compare_digest(expected, signature_header.strip())


def _verify_x_signature(
    raw_body: bytes, signature_header: str | None, consumer_secret: str
) -> bool:
    if not consumer_secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    digest = hmac.new(consumer_secret.encode("utf-8"), raw_body, hashlib.sha256).digest()
    expected = "sha256=" + base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature_header.strip())


@router.get("/meta")
@router.get("/whatsapp")
async def meta_webhook_verify(
    hub_mode: str = Query(..., alias="hub.mode"),
    hub_verify_token: str = Query(..., alias="hub.verify_token"),
    hub_challenge: str = Query(..., alias="hub.challenge"),
    settings: Settings = Depends(get_settings),
) -> Response:
    expected = settings.WHATSAPP_WEBHOOK_VERIFY_TOKEN
    if hub_mode == "subscribe" and expected and hmac.compare_digest(hub_verify_token, expected):
        return Response(content=hub_challenge, media_type="text/plain")
    raise UnauthorizedException(
        message="Invalid Meta webhook verification token.",
        code=ErrorCode.WEBHOOK_SIGNATURE_INVALID,
    )


@router.post("/meta")
@router.post("/whatsapp")
async def meta_webhook_receive(
    request: Request,
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    raw_body = await request.body()
    sig = request.headers.get("X-Hub-Signature-256")
    secrets_to_try = [
        s
        for s in (
            settings.FACEBOOK_APP_SECRET,
            settings.WHATSAPP_APP_SECRET,
            settings.INSTAGRAM_APP_SECRET,
        )
        if s
    ]
    if not secrets_to_try or not any(_verify_meta_signature(raw_body, sig, sec) for sec in secrets_to_try):
        raise UnauthorizedException(
            message="Webhook signature verification failed.",
            code=ErrorCode.WEBHOOK_SIGNATURE_INVALID,
        )

    payload = json.loads(raw_body.decode("utf-8") or "{}")
    event_id = hashlib.sha256(raw_body).hexdigest()
    obj_type = str(payload.get("object", "meta"))
    provider = (
        WebhookProvider.WHATSAPP
        if obj_type == "whatsapp_business_account"
        else WebhookProvider.FACEBOOK
    )

    repo = WebhookEventRepository(db)
    is_new = await repo.record_if_new(
        provider=provider.value,
        event_id=event_id,
        event_type=obj_type,
        payload_summary={"object": obj_type, "entries": len(payload.get("entry", []))},
    )

    statuses_updated = 0
    inbound_windows_updated = 0
    external_deletions_detected = 0
    if is_new and provider == WebhookProvider.WHATSAPP:
        now = utc_now()
        for entry in payload.get("entry", []) or []:
            for change in entry.get("changes", []) or []:
                value = change.get("value") or {}
                meta_phone_id = str((value.get("metadata") or {}).get("phone_number_id") or "")

                # Track inbound customer messages to record 24-hour customer service window
                for in_msg in value.get("messages", []) or []:
                    sender_raw = str(in_msg.get("from") or "").strip()
                    if sender_raw and meta_phone_id:
                        digits = "".join(ch for ch in sender_raw if ch.isdigit())
                        if digits:
                            try:
                                await redis_mgr.get_async_client().set(
                                    f"wa:window:{meta_phone_id}:{digits}",
                                    now.isoformat(),
                                    ex=86400,
                                )
                                inbound_windows_updated += 1
                            except Exception as exc:
                                logger.debug("whatsapp_window_cache_failed", error=str(exc))

                for status_item in value.get("statuses", []) or []:
                    wamid = status_item.get("id")
                    delivery_status = str(status_item.get("status") or "").lower().strip()
                    if not wamid or not delivery_status:
                        continue
                    event_ts = _parse_unix_ts(status_item.get("timestamp"), now)
                    st_dedup = f"wa:{wamid}:{delivery_status}:{status_item.get('timestamp') or ''}"
                    is_new_status = await repo.record_if_new(
                        provider=WebhookProvider.WHATSAPP.value,
                        event_id=st_dedup,
                        event_type=f"status.{delivery_status}",
                        payload_summary={"wamid": str(wamid), "status": delivery_status},
                    )
                    if not is_new_status:
                        continue

                    existing_jobs = await db[Collections.PUBLISH_JOBS].find(
                        {"platform": "whatsapp", "external_post_id": str(wamid)}
                    ).to_list(length=20)
                    for job_doc in existing_jobs:
                        cur_st = str(job_doc.get("whatsapp_message_status") or "accepted").lower()
                        cur_rank = _WA_STATUS_RANK.get(cur_st, 0)
                        new_rank = _WA_STATUS_RANK.get(delivery_status, 0)
                        set_fields: dict[str, Any] = {
                            "webhook_delivery_updated_at": now,
                            "updated_at": now,
                        }
                        if new_rank >= cur_rank or delivery_status == "failed":
                            set_fields["whatsapp_message_status"] = delivery_status
                            set_fields["webhook_delivery_status"] = delivery_status
                        if delivery_status == "sent" and not job_doc.get("whatsapp_sent_at"):
                            set_fields["whatsapp_sent_at"] = event_ts
                        elif delivery_status == "delivered":
                            set_fields["whatsapp_delivered_at"] = event_ts
                            if not job_doc.get("whatsapp_sent_at"):
                                set_fields["whatsapp_sent_at"] = event_ts
                        elif delivery_status == "read":
                            set_fields["whatsapp_read_at"] = event_ts
                            if not job_doc.get("whatsapp_delivered_at"):
                                set_fields["whatsapp_delivered_at"] = event_ts
                        elif delivery_status == "failed":
                            raw_errs = status_item.get("errors")
                            set_fields["whatsapp_failed_at"] = event_ts
                            set_fields["webhook_delivery_errors"] = raw_errs
                            if isinstance(raw_errs, list) and raw_errs:
                                first_err = raw_errs[0] if isinstance(raw_errs[0], dict) else {}
                                reason = str(
                                    first_err.get("message")
                                    or first_err.get("title")
                                    or "WhatsApp delivery failed"
                                )
                                set_fields["whatsapp_error_reason"] = reason[:300]
                        if status_item.get("recipient_id") and not job_doc.get("whatsapp_recipient_masked"):
                            set_fields["whatsapp_recipient_masked"] = mask_phone_number(
                                str(status_item["recipient_id"])
                            )
                        res = await db[Collections.PUBLISH_JOBS].update_one(
                            {"_id": job_doc["_id"]},
                            {"$set": set_fields},
                        )
                        statuses_updated += int(res.modified_count)
    elif is_new and obj_type == "page":
        # Facebook Page feed webhook detects external deletions without discarding analytics
        now = utc_now()
        for entry in payload.get("entry", []) or []:
            for change in entry.get("changes", []) or []:
                if change.get("field") != "feed":
                    continue
                value = change.get("value") or {}
                verb = str(value.get("verb") or "").lower().strip()
                item = str(value.get("item") or "").lower().strip()
                if verb in ("remove", "delete") and item in (
                    "status",
                    "post",
                    "photo",
                    "video",
                    "share",
                ):
                    candidate_ids = [
                        str(cid)
                        for cid in (
                            value.get("post_id"),
                            value.get("video_id"),
                            value.get("photo_id"),
                        )
                        if cid
                    ]
                    if candidate_ids:
                        res = await db[Collections.PUBLISH_JOBS].update_many(
                            {
                                "platform": "facebook",
                                "external_post_id": {"$in": candidate_ids},
                                "publication_status": {
                                    "$ne": PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value
                                },
                            },
                            {
                                "$set": {
                                    "publication_status": PublicationStatus.DELETED_EXTERNALLY.value,
                                    "provider_status": PublicationStatus.DELETED_EXTERNALLY.value,
                                    "publication_status_checked_at": now,
                                    "publication_status_reason": "Deleted directly on Facebook (detected via webhook).",
                                    "deleted_at": now,
                                    "deletion_source": "external",
                                    "deleted_from_provider_at": now,
                                    "updated_at": now,
                                }
                            },
                        )
                        external_deletions_detected += int(res.modified_count)

    return ok_response(
        {
            "received": True,
            "duplicate": not is_new,
            "statuses_updated": statuses_updated,
            "inbound_windows_updated": inbound_windows_updated,
            "external_deletions_detected": external_deletions_detected,
        },
        message="Meta webhook processed.",
        request=request,
    )


@router.post("/telegram")
async def telegram_webhook_receive(
    request: Request,
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Process official Telegram Bot API webhook updates with secret-token verification & deduplication."""
    expected_secret = (settings.TELEGRAM_WEBHOOK_SECRET or "").strip()
    incoming_secret = (request.headers.get("X-Telegram-Bot-Api-Secret-Token") or "").strip()
    if not expected_secret or not incoming_secret or not hmac.compare_digest(incoming_secret, expected_secret):
        raise UnauthorizedException(
            message="Telegram webhook secret token verification failed.",
            code=ErrorCode.WEBHOOK_SIGNATURE_INVALID,
        )

    raw_body = await request.body()
    payload = json.loads(raw_body.decode("utf-8") or "{}")
    update_id = payload.get("update_id")
    event_id = f"tg_upd:{update_id}" if update_id is not None else hashlib.sha256(raw_body).hexdigest()

    repo = WebhookEventRepository(db)
    is_new = await repo.record_if_new(
        provider=WebhookProvider.TELEGRAM.value,
        event_id=event_id,
        event_type="telegram_update",
        payload_summary={"update_id": update_id, "keys": list(payload.keys())[:8]},
    )

    accounts_updated = 0
    messages_processed = 0
    reactions_updated = 0

    if is_new:
        now = utc_now()
        # 1. Cache incoming messages/channel posts for challenge verification & track edits
        for msg_key in ("channel_post", "edited_channel_post", "message", "edited_message"):
            msg = payload.get(msg_key)
            if not isinstance(msg, dict):
                continue
            chat = msg.get("chat") or {}
            chat_id = str(chat.get("id") or "")
            text = str(msg.get("text") or msg.get("caption") or "").strip()
            if chat_id and text:
                try:
                    r_client = redis_mgr.get_async_client()
                    cache_key = f"tg:verify_msg:{chat_id}"
                    await r_client.lpush(cache_key, text[:512])
                    await r_client.ltrim(cache_key, 0, 24)
                    await r_client.expire(cache_key, 600)
                except Exception as exc:
                    logger.debug("telegram_verify_msg_cache_failed", error=str(exc))
                messages_processed += 1

            if msg_key in ("edited_channel_post", "edited_message") and chat_id and msg.get("message_id"):
                msg_id_str = str(msg["message_id"])
                await db[Collections.PUBLISH_JOBS].update_many(
                    {
                        "platform": "telegram",
                        "$or": [
                            {"external_post_id": msg_id_str},
                            {"provider_ids.message_ids": msg_id_str},
                        ],
                    },
                    {"$set": {"provider_last_edited_at": now, "updated_at": now}},
                )

        # 2. Bot membership / admin permission changes -> update connected account status
        my_member = payload.get("my_chat_member")
        if isinstance(my_member, dict):
            chat = my_member.get("chat") or {}
            chat_id = str(chat.get("id") or "")
            chat_type = str(chat.get("type") or "")
            new_member = my_member.get("new_chat_member") or {}
            member_status = str(new_member.get("status") or "")
            if chat_id and member_status:
                has_posting_rights = True
                err_reason: str | None = None
                if member_status in ("left", "kicked"):
                    has_posting_rights = False
                    err_reason = "SocialSphere bot was removed from this Telegram channel/group."
                elif chat_type == "channel" and not (
                    member_status == "creator"
                    or (member_status == "administrator" and bool(new_member.get("can_post_messages")))
                ):
                    has_posting_rights = False
                    err_reason = "SocialSphere bot lost 'Post Messages' administrator permission in this channel."
                elif chat_type in ("group", "supergroup") and member_status == "restricted" and not new_member.get("can_send_messages"):
                    has_posting_rights = False
                    err_reason = "SocialSphere bot is restricted from sending messages in this group."

                granted_perms = sorted(
                    k for k, v in new_member.items() if k.startswith("can_") and v is True
                )
                acct_type = (
                    AccountType.TELEGRAM_CHANNEL.value
                    if chat_type == "channel"
                    else AccountType.TELEGRAM_GROUP.value
                )
                res = await db[Collections.SOCIAL_ACCOUNTS].update_many(
                    {
                        "platform": "telegram",
                        "platform_account_id": chat_id,
                        "status": {"$ne": ConnectionStatus.DISCONNECTED.value},
                    },
                    {
                        "$set": {
                            "status": (
                                ConnectionStatus.CONNECTED.value
                                if has_posting_rights
                                else ConnectionStatus.ERROR.value
                            ),
                            "last_error": err_reason,
                            "account_type": acct_type,
                            "metadata.bot_status": member_status,
                            "metadata.permissions": granted_perms,
                            "scopes": granted_perms or ["can_post_messages"],
                            "updated_at": now,
                        }
                    },
                )
                accounts_updated += int(res.modified_count)

        # 3. Supported reaction updates -> store genuinely received counts without fabricating reach/views
        react_count = payload.get("message_reaction_count")
        if isinstance(react_count, dict) and react_count.get("message_id"):
            msg_id_str = str(react_count["message_id"])
            raw_reactions = react_count.get("reactions") or []
            reaction_map: dict[str, int] = {}
            total_reactions = 0
            for item in raw_reactions:
                if not isinstance(item, dict):
                    continue
                cnt = int(item.get("total_count") or 0)
                rtype = item.get("type") or {}
                label = str(rtype.get("emoji") or rtype.get("custom_emoji_id") or "reaction")
                reaction_map[label] = reaction_map.get(label, 0) + cnt
                total_reactions += cnt
            res = await db[Collections.PUBLISH_JOBS].update_many(
                {
                    "platform": "telegram",
                    "$or": [
                        {"external_post_id": msg_id_str},
                        {"provider_ids.message_ids": msg_id_str},
                    ],
                },
                {
                    "$set": {
                        "telegram_reactions": reaction_map,
                        "telegram_reactions_total": total_reactions,
                        "telegram_reactions_updated_at": now,
                        "updated_at": now,
                    }
                },
            )
            reactions_updated += int(res.modified_count)

    return ok_response(
        {
            "received": True,
            "duplicate": not is_new,
            "accounts_updated": accounts_updated,
            "messages_processed": messages_processed,
            "reactions_updated": reactions_updated,
        },
        message="Telegram webhook processed.",
        request=request,
    )


@router.get("/x")
async def x_webhook_crc(
    crc_token: str = Query(..., min_length=4),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    secret = settings.X_CLIENT_SECRET
    if not secret:
        raise UnauthorizedException(
            message="X webhook secret not configured.",
            code=ErrorCode.WEBHOOK_SIGNATURE_INVALID,
        )
    digest = hmac.new(secret.encode("utf-8"), crc_token.encode("utf-8"), hashlib.sha256).digest()
    return {"response_token": "sha256=" + base64.b64encode(digest).decode("ascii")}


@router.post("/x")
async def x_webhook_receive(
    request: Request,
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    raw_body = await request.body()
    sig = request.headers.get("x-twitter-webhooks-signature")
    if not _verify_x_signature(raw_body, sig, settings.X_CLIENT_SECRET):
        raise UnauthorizedException(
            message="X webhook signature verification failed.",
            code=ErrorCode.WEBHOOK_SIGNATURE_INVALID,
        )

    payload = json.loads(raw_body.decode("utf-8") or "{}")
    event_id = hashlib.sha256(raw_body).hexdigest()
    repo = WebhookEventRepository(db)
    is_new = await repo.record_if_new(
        provider=WebhookProvider.X.value,
        event_id=event_id,
        event_type="x_event",
        payload_summary={"keys": list(payload.keys())[:10]},
    )
    external_deletions_detected = 0
    if is_new and isinstance(payload.get("tweet_delete_events"), list):
        now = utc_now()
        deleted_ids = [
            str((ev.get("status") or {}).get("id") or "")
            for ev in payload["tweet_delete_events"]
            if isinstance(ev, dict) and (ev.get("status") or {}).get("id")
        ]
        if deleted_ids:
            res = await db[Collections.PUBLISH_JOBS].update_many(
                {
                    "platform": "x",
                    "external_post_id": {"$in": deleted_ids},
                    "publication_status": {
                        "$ne": PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value
                    },
                },
                {
                    "$set": {
                        "publication_status": PublicationStatus.DELETED_EXTERNALLY.value,
                        "provider_status": PublicationStatus.DELETED_EXTERNALLY.value,
                        "publication_status_checked_at": now,
                        "publication_status_reason": "Deleted directly on X (detected via webhook).",
                        "deleted_at": now,
                        "deletion_source": "external",
                        "deleted_from_provider_at": now,
                        "updated_at": now,
                    }
                },
            )
            external_deletions_detected += int(res.modified_count)

    return ok_response(
        {
            "received": True,
            "duplicate": not is_new,
            "external_deletions_detected": external_deletions_detected,
        },
        message="X webhook processed.",
        request=request,
    )


def _decode_meta_signed_request(signed_request: str, secrets: list[str]) -> dict[str, Any] | None:
    if "." not in signed_request or not secrets:
        return None
    encoded_sig, encoded_payload = signed_request.split(".", 1)
    pad = "=" * ((4 - len(encoded_sig) % 4) % 4)
    try:
        raw_sig = base64.urlsafe_b64decode(encoded_sig + pad)
    except Exception:
        return None
    verified = False
    for sec in secrets:
        expected_sig = hmac.new(
            sec.encode("utf-8"), encoded_payload.encode("utf-8"), hashlib.sha256
        ).digest()
        if hmac.compare_digest(raw_sig, expected_sig):
            verified = True
            break
    if not verified:
        return None
    pad_p = "=" * ((4 - len(encoded_payload) % 4) % 4)
    try:
        decoded = base64.urlsafe_b64decode(encoded_payload + pad_p).decode("utf-8")
        data = json.loads(decoded)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


@router.post("/meta/data-deletion")
async def meta_data_deletion_callback(
    request: Request,
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Handle official Meta user data-deletion signed_request callback."""
    form = await request.form()
    signed_req = str(form.get("signed_request") or "")
    secrets = [
        s
        for s in (
            settings.FACEBOOK_APP_SECRET,
            settings.INSTAGRAM_APP_SECRET,
            settings.WHATSAPP_APP_SECRET,
        )
        if s
    ]
    decoded = _decode_meta_signed_request(signed_req, secrets)
    if decoded is None:
        raise UnauthorizedException(
            message="Invalid Meta data-deletion signed_request.",
            code=ErrorCode.WEBHOOK_SIGNATURE_INVALID,
        )
    provider_uid = str(decoded.get("user_id") or "").strip()
    now = utc_now()
    code = hashlib.sha256(f"{provider_uid}:{now.isoformat()}".encode()).hexdigest()[:16]
    if provider_uid:
        accts = await db[Collections.SOCIAL_ACCOUNTS].find(
            {"platform": {"$in": ["facebook", "instagram"]}, "platform_account_id": provider_uid}
        ).to_list(length=50)
        acct_ids = [a["_id"] for a in accts]
        if acct_ids:
            await db[Collections.OAUTH_CONNECTIONS].delete_many({"social_account_id": {"$in": acct_ids}})
            await db[Collections.ANALYTICS_SNAPSHOTS].delete_many({"social_account_id": {"$in": acct_ids}})
            await db[Collections.ANALYTICS].delete_many({"social_account_id": {"$in": acct_ids}})
            await db[Collections.SOCIAL_ACCOUNTS].delete_many({"_id": {"$in": acct_ids}})

    await WebhookEventRepository(db).record_if_new(
        provider=WebhookProvider.FACEBOOK.value,
        event_id=f"meta_deletion:{code}",
        event_type="user_data_deletion",
        payload_summary={"provider_user_id": provider_uid, "confirmation_code": code},
    )
    status_url = f"{str(request.base_url).rstrip('/')}/api/v1/webhooks/meta/data-deletion/{code}"
    return {"url": status_url, "confirmation_code": code}


@router.get("/meta/data-deletion/{confirmation_code}")
async def meta_data_deletion_status(
    confirmation_code: str,
    request: Request,
    db: AsyncDatabase = Depends(get_db),
) -> dict[str, Any]:
    event = await db[Collections.WEBHOOK_EVENTS].find_one(
        {"event_id": f"meta_deletion:{confirmation_code}"}
    )
    return ok_response(
        {
            "confirmation_code": confirmation_code,
            "status": "completed" if event else "unknown",
        },
        message="Meta data deletion status retrieved.",
        request=request,
    )
