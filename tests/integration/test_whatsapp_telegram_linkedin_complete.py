"""Comprehensive Phase 17 integration tests for WhatsApp Cloud API, Telegram Bot API,
and LinkedIn OAuth/Publishing/Analytics/Deletion.
"""

import hashlib
import hmac
import json
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from app.core.config import get_settings
from app.core.database import Collections, get_db_manager, to_object_id
from app.core.encryption import TokenEncryptor
from app.core.redis import get_redis_manager
from app.enums.media import MediaStatus, MediaType
from app.enums.post import PostStatus, PublishJobStatus
from app.enums.social import AccountType, ConnectionStatus, SocialPlatform
from app.integrations.base import OAuthTokenBundle, SocialProfileCandidate
from app.integrations.linkedin.adapter import LinkedInAdapter
from app.integrations.telegram.adapter import TelegramAdapter
from app.integrations.whatsapp.adapter import WhatsAppAdapter, mask_phone_number
from app.utils.time import utc_now
from httpx import AsyncClient

_ORIG_ASYNC_GET = httpx.AsyncClient.get


def _mock_response(
    status_code: int,
    payload: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
    content: bytes | None = None,
) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    if payload is not None:
        raw = json.dumps(payload).encode("utf-8")
        resp.content = raw
        resp.text = raw.decode("utf-8")
        resp.json.return_value = payload
    else:
        raw = content or b""
        resp.content = raw
        resp.text = raw.decode("utf-8", errors="ignore")
        resp.json.return_value = {}
    resp.headers = httpx.Headers(headers or {})
    return resp


async def _seed_media_doc(
    *,
    user_id: str,
    media_type: MediaType,
    filename: str,
    mime_type: str,
    size_bytes: int = 12345,
) -> str:
    db = get_db_manager().get_async_db()
    now = utc_now()
    uid = to_object_id(user_id)
    res = await db[Collections.MEDIA].insert_one(
        {
            "user_id": uid,
            "filename": filename,
            "media_type": media_type.value,
            "mime_type": mime_type,
            "file_size_bytes": size_bytes,
            "object_key": f"users/{user_id}/{filename}",
            "storage_key": f"users/{user_id}/{filename}",
            "public_url": f"https://r2.test.local/{user_id}/{filename}",
            "status": MediaStatus.READY.value,
            "created_at": now,
            "updated_at": now,
        }
    )
    return str(res.inserted_id)


async def _seed_account(
    *,
    user_id: str,
    platform: SocialPlatform,
    account_type: AccountType,
    platform_account_id: str,
    username: str,
    display_name: str,
    access_token: str,
    scopes: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    status: ConnectionStatus = ConnectionStatus.CONNECTED,
) -> str:
    db = get_db_manager().get_async_db()
    now = utc_now()
    uid = to_object_id(user_id)
    res = await db[Collections.SOCIAL_ACCOUNTS].insert_one(
        {
            "user_id": uid,
            "platform": platform.value,
            "account_type": account_type.value,
            "platform_account_id": platform_account_id,
            "username": username,
            "display_name": display_name,
            "status": status.value,
            "scopes": scopes or [],
            "token_expires_at": now + timedelta(days=30),
            "metadata": metadata or {},
            "created_at": now,
            "updated_at": now,
        }
    )
    acct_id = res.inserted_id
    enc = TokenEncryptor(get_settings())
    await db[Collections.OAUTH_CONNECTIONS].insert_one(
        {
            "user_id": uid,
            "social_account_id": acct_id,
            "platform": platform.value,
            "access_token_encrypted": enc.encrypt(access_token),
            "refresh_token_encrypted": None,
            "token_type": "Bearer",
            "token_expires_at": now + timedelta(days=30),
            "revoked_at": None,
            "scopes": scopes or [],
            "created_at": now,
            "updated_at": now,
        }
    )
    return str(acct_id)


# ============================================================================
# 1. WHATSAPP CLOUD API TESTS
# ============================================================================


@pytest.mark.asyncio
async def test_whatsapp_connect_templates_publish_webhook_history_and_insights(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user_a = await verified_user_factory(email="wa_user_a@example.com")
    user_b = await verified_user_factory(email="wa_user_b@example.com")
    headers_a = user_a["headers"]
    headers_b = user_b["headers"]

    # 1. Connect & validate WhatsApp Business phone + WABA
    async def _fake_async_get(self: Any, url: str, *args: Any, **kwargs: Any) -> Any:
        url_str = str(url)
        if url_str.startswith("/api/") or "testserver" in url_str:
            return await _ORIG_ASYNC_GET(self, url, *args, **kwargs)
        if "/debug_token" in url_str:
            return _mock_response(
                200,
                {
                    "data": {
                        "is_valid": True,
                        "expires_at": 1999999999,
                        "scopes": ["whatsapp_business_management", "whatsapp_business_messaging"],
                    }
                },
            )
        if "/message_templates" in url:
            return _mock_response(
                200,
                {
                    "data": [
                        {
                            "id": "tpl_1",
                            "name": "order_update",
                            "status": "APPROVED",
                            "language": "en_US",
                            "category": "UTILITY",
                            "components": [],
                        }
                    ]
                },
            )
        return _mock_response(
            200,
            {
                "id": "100200300400",
                "display_phone_number": "+1 555 010 9999",
                "verified_name": "Socialsphere Test Biz",
                "quality_rating": "GREEN",
                "code_verification_status": "VERIFIED",
            },
        )

    with patch("httpx.AsyncClient.get", new=_fake_async_get):
        conn_resp = await client.post(
            "/api/v1/connections/whatsapp/connect",
            headers=headers_a,
            json={
                "phone_number_id": "100200300400",
                "waba_id": "900800700600",
                "access_token": "secret_wa_token_xyz_123",
            },
        )
        assert conn_resp.status_code == 200, conn_resp.text
        acct = conn_resp.json()["data"]
        assert acct["platform"] == "whatsapp"
        assert acct["display_name"] == "Socialsphere Test Biz"
        # Ensure token never leaks in API response
        assert "secret_wa_token_xyz_123" not in conn_resp.text

        tpl_resp = await client.get(
            f"/api/v1/connections/whatsapp/templates?account_id={acct['id']}",
            headers=headers_a,
        )
        assert tpl_resp.status_code == 200, tpl_resp.text
        tpl_data = tpl_resp.json()["data"]
        assert tpl_data["supported"] is True
        assert tpl_data["templates"][0]["name"] == "order_update"

    # Cross-user access prevention
    cross_tpl = await client.get(
        f"/api/v1/connections/whatsapp/templates?account_id={acct['id']}",
        headers=headers_b,
    )
    assert cross_tpl.status_code in (403, 404)

    # Seed image, video, document, audio media docs
    img_id = await _seed_media_doc(
        user_id=user_a["user"]["id"],
        media_type=MediaType.IMAGE,
        filename="promo.jpg",
        mime_type="image/jpeg",
    )
    vid_id = await _seed_media_doc(
        user_id=user_a["user"]["id"],
        media_type=MediaType.VIDEO,
        filename="clip.mp4",
        mime_type="video/mp4",
    )
    doc_id = await _seed_media_doc(
        user_id=user_a["user"]["id"],
        media_type=MediaType.DOCUMENT,
        filename="invoice.pdf",
        mime_type="application/pdf",
    )
    aud_id = await _seed_media_doc(
        user_id=user_a["user"]["id"],
        media_type=MediaType.AUDIO,
        filename="voice.mp3",
        mime_type="audio/mpeg",
    )

    # 2. Adapter-level validation & publishing across Text, Image, Video, Document, Audio, Approved Template
    adapter = WhatsAppAdapter()
    wa_sent_payloads: list[dict[str, Any]] = []

    def _fake_sync_post(self: Any, url: str, *args: Any, **kwargs: Any) -> MagicMock:
        if "/media" in url:
            return _mock_response(200, {"id": "wa_media_up_1"})
        if "/messages" in url:
            payload = kwargs.get("json") or {}
            wa_sent_payloads.append(payload)
            idx = len(wa_sent_payloads)
            return _mock_response(
                200,
                {"messages": [{"id": f"wamid.TEST_{idx}"}]},
            )
        return _mock_response(404, {})

    def _fake_sync_get(self: Any, url: str, *args: Any, **kwargs: Any) -> MagicMock:
        if "/message_templates" in url:
            return _mock_response(200, {"data": [{"name": "order_update", "status": "APPROVED"}]})
        return _mock_response(200, content=b"%PDF-1.4\ntest-bytes")

    # Reject bad E.164 & missing consent when enforce_compliance_flags=True
    val_errs, _val_warns = adapter.validate_post(
        variant={
            "caption": "hi",
            "recipient_phone": "9876543210",
            "whatsapp_consent_confirmed": False,
            "platform_settings": {"enforce_compliance_flags": True},
        },
        media_items=[],
        account={"metadata": {"waba_id": "900800700600"}},
    )
    assert val_errs
    assert any("international" in e.lower() or "recipient" in e.lower() for e in val_errs)
    assert any("consent" in e.lower() for e in val_errs)

    with patch("httpx.Client.post", new=_fake_sync_post), patch(
        "httpx.Client.get", new=_fake_sync_get
    ):
        for m_items, ps in [
            ([], {"recipient_phone": "+15551234567", "content_type": "text"}),
            (
                [{"media_type": "image", "mime_type": "image/jpeg", "download_url": "https://cdn.test/a.jpg", "filename": "a.jpg"}],
                {"recipient_phone": "+15551234567", "content_type": "image"},
            ),
            (
                [{"media_type": "video", "mime_type": "video/mp4", "download_url": "https://cdn.test/v.mp4", "filename": "v.mp4"}],
                {"recipient_phone": "+15551234567", "content_type": "video"},
            ),
            (
                [{"media_type": "document", "mime_type": "application/pdf", "download_url": "https://cdn.test/d.pdf", "filename": "invoice.pdf"}],
                {"recipient_phone": "+15551234567", "content_type": "document"},
            ),
            (
                [{"media_type": "audio", "mime_type": "audio/mpeg", "download_url": "https://cdn.test/a.mp3", "filename": "voice.mp3"}],
                {"recipient_phone": "+15551234567", "content_type": "audio"},
            ),
            (
                [],
                {
                    "recipient_phone": "+15551234567",
                    "content_type": "template",
                    "template_name": "order_update",
                    "template_language": "en_US",
                },
            ),
        ]:
            outcome = adapter.publish_post_sync(
                access_token="secret_wa_token_xyz_123",
                account={"platform_account_id": "100200300400", "metadata": {"waba_id": "900800700600"}},
                snapshot={"caption": "Hello WhatsApp customer", **ps},
                uploaded_media=m_items,
            )
            assert outcome.success is True
            assert outcome.extra["whatsapp_message_status"] == "accepted"

    assert [p["type"] for p in wa_sent_payloads] == [
        "text",
        "image",
        "video",
        "document",
        "audio",
        "template",
    ]
    assert img_id and vid_id and doc_id and aud_id

    # 3. End-to-end API publish -> accepted (NOT delivered) -> HMAC webhook status lifecycle
    post_res = await client.post(
        "/api/v1/posts",
        headers=headers_a,
        json={"description": "Order dispatched", "target_account_ids": [acct["id"]]},
    )
    assert post_res.status_code == 201, post_res.text
    post_data = post_res.json()["data"]
    var_id = post_data["variants"][0]["id"]

    patch_var = await client.patch(
        f"/api/v1/posts/{post_data['id']}/variants/{var_id}",
        headers=headers_a,
        json={
            "version": 1,
            "caption": "Order #42 dispatched",
            "recipient_phone": "+15557654321",
            "whatsapp_consent_confirmed": True,
            "whatsapp_window_confirmed": True,
        },
    )
    assert patch_var.status_code == 200, patch_var.text

    with patch("httpx.Client.post", new=_fake_sync_post), patch(
        "httpx.Client.get", new=_fake_sync_get
    ):
        pub_res = await client.post(
            f"/api/v1/posts/{post_data['id']}/publish",
            headers=headers_a,
            json={"confirm_publish": True, "expected_version": patch_var.json()["data"]["version"]},
        )
        assert pub_res.status_code == 202, pub_res.text

    hist_resp = await client.get("/api/v1/history?platform=whatsapp", headers=headers_a)
    assert hist_resp.status_code == 200
    pub_item = hist_resp.json()["data"]["items"][0]
    wamid = pub_item["external_post_id"]
    assert wamid.startswith("wamid.TEST_")
    assert pub_item["whatsapp_details"]["message_status"] == "accepted"
    assert pub_item["whatsapp_details"]["recipient_masked"] == mask_phone_number("+15557654321")
    assert "+15557654321" not in json.dumps(pub_item)

    # Webhook verification (GET)
    verify_ok = await client.get(
        "/api/v1/webhooks/whatsapp?hub.mode=subscribe&hub.verify_token=wa_verify_test_token&hub.challenge=CHALLENGE_99"
    )
    assert verify_ok.status_code == 200
    assert verify_ok.text == "CHALLENGE_99"

    # Webhook signature verification (POST)
    secret = get_settings().WHATSAPP_APP_SECRET.encode("utf-8")

    def _signed_headers(raw_body: bytes) -> dict[str, str]:
        sig = "sha256=" + hmac.new(secret, raw_body, hashlib.sha256).hexdigest()
        return {"X-Hub-Signature-256": sig, "Content-Type": "application/json"}

    # Bad signature rejected
    bad_wh = await client.post(
        "/api/v1/webhooks/whatsapp",
        content=b"{}",
        headers={"X-Hub-Signature-256": "sha256=deadbeef", "Content-Type": "application/json"},
    )
    assert bad_wh.status_code in (401, 403)

    # Sent -> Delivered -> Read + Duplicate check + Inbound 24h window
    for idx, st in enumerate(["sent", "delivered", "read"], start=1):
        event_body = json.dumps(
            {
                "object": "whatsapp_business_account",
                "entry": [
                    {
                        "id": "900800700600",
                        "changes": [
                            {
                                "field": "messages",
                                "value": {
                                    "metadata": {"phone_number_id": "100200300400"},
                                    "statuses": [
                                        {
                                            "id": wamid,
                                            "status": st,
                                            "timestamp": str(1700000000 + idx),
                                            "recipient_id": "15557654321",
                                        }
                                    ],
                                    "messages": (
                                        [
                                            {
                                                "from": "15557654321",
                                                "id": "wamid.INBOUND_1",
                                                "timestamp": "1700000010",
                                                "type": "text",
                                                "text": {"body": "Yes please"},
                                            }
                                        ]
                                        if idx == 1
                                        else []
                                    ),
                                },
                            }
                        ],
                    }
                ],
            }
        ).encode("utf-8")
        wh_res = await client.post(
            "/api/v1/webhooks/whatsapp", content=event_body, headers=_signed_headers(event_body)
        )
        assert wh_res.status_code == 200
        if idx == 2:
            # Duplicate webhook delivery
            dup_res = await client.post(
                "/api/v1/webhooks/whatsapp", content=event_body, headers=_signed_headers(event_body)
            )
            assert dup_res.json()["data"]["duplicate"] is True

    # Verify inbound opened 24h Redis window
    redis_client = get_redis_manager().get_async_client()
    assert await redis_client.exists("wa:window:100200300400:15557654321") == 1

    # Insights reflect read status & campaign aggregate, with no fake likes/comments
    ins_resp = await client.get(
        f"/api/v1/history/{pub_item['publication_id']}/insights", headers=headers_a
    )
    assert ins_resp.status_code == 200, ins_resp.text
    wa_det = ins_resp.json()["data"]["whatsapp_details"]
    assert wa_det["message_status"] == "read"
    assert wa_det["delivered_at"] is not None
    assert wa_det["read_at"] is not None
    assert wa_det["campaign_summary"]["read"] >= 1

    # Failed delivery event check on second message
    db = get_db_manager().get_async_db()
    failed_wamid = "wamid.FAIL_999"
    await db[Collections.PUBLISH_JOBS].update_one(
        {"_id": to_object_id(pub_item["id"])},
        {"$set": {"external_post_id": failed_wamid}},
    )
    fail_body = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "900800700600",
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "metadata": {"phone_number_id": "100200300400"},
                                "statuses": [
                                    {
                                        "id": failed_wamid,
                                        "status": "failed",
                                        "timestamp": "1700000200",
                                        "errors": [{"code": 131026, "title": "Recipient unavailable"}],
                                    }
                                ],
                            },
                        }
                    ],
                }
            ],
        }
    ).encode("utf-8")
    fail_wh = await client.post(
        "/api/v1/webhooks/whatsapp", content=fail_body, headers=_signed_headers(fail_body)
    )
    assert fail_wh.status_code == 200
    updated_job = await db[Collections.PUBLISH_JOBS].find_one({"_id": to_object_id(pub_item["id"])})
    assert updated_job is not None
    assert updated_job["whatsapp_message_status"] == "failed"
    assert "Recipient unavailable" in (updated_job.get("whatsapp_error_reason") or "")


# ============================================================================
# 2. TELEGRAM BOT API TESTS
# ============================================================================


@pytest.mark.asyncio
async def test_telegram_connection_webhook_album_publish_reactions_and_deletion(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="tg_owner@example.com")
    headers = user["headers"]

    # 1. Challenge -> Telegram webhook caches message (avoids getUpdates 409) -> connect verified channel
    async def _tg_api_mock(self: Any, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if method == "getMe":
            return {"id": 999999999, "is_bot": True, "username": "SocialsphereTestBot"}
        if method == "getChat":
            chat_ref = str((params or {}).get("chat_id") or "")
            if chat_ref == "555111222":
                return {"id": 555111222, "type": "private", "first_name": "Alex", "username": "alex_priv"}
            return {
                "id": -100777888999,
                "type": "channel",
                "title": "Socialsphere Announcements",
                "username": "socialsphere_channel",
            }
        if method == "getChatMember":
            return {"status": "administrator", "can_post_messages": True, "can_delete_messages": True}
        raise AssertionError(f"Unexpected Telegram async call: {method}")

    with patch.object(TelegramAdapter, "_call_async", new=_tg_api_mock):
        chal_res = await client.post(
            "/api/v1/connections/telegram/challenge",
            headers=headers,
            json={"chat_id": "@socialsphere_channel"},
        )
        assert chal_res.status_code == 200, chal_res.text
        code = chal_res.json()["data"]["verification_code"]

        # Wrong secret header rejected (when configured)
        with patch.object(get_settings(), "TELEGRAM_WEBHOOK_SECRET", "tg_secret_456"):
            bad_wh = await client.post(
                "/api/v1/webhooks/telegram",
                json={"update_id": 1001},
                headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
            )
            assert bad_wh.status_code in (401, 403)

            good_wh = await client.post(
                "/api/v1/webhooks/telegram",
                json={
                    "update_id": 1001,
                    "channel_post": {
                        "message_id": 77,
                        "chat": {"id": -100777888999, "type": "channel", "username": "socialsphere_channel"},
                        "text": f"Verification code: {code}",
                    },
                },
                headers={"X-Telegram-Bot-Api-Secret-Token": "tg_secret_456"},
            )
            assert good_wh.status_code == 200

        # Unauthorized wrong code rejected
        bad_conn = await client.post(
            "/api/v1/connections/telegram/connect",
            headers=headers,
            json={"chat_id": "@socialsphere_channel", "verification_code": "WRONG999"},
        )
        assert bad_conn.status_code in (400, 401)

        ok_conn = await client.post(
            "/api/v1/connections/telegram/connect",
            headers=headers,
            json={"chat_id": "@socialsphere_channel", "verification_code": code},
        )
        assert ok_conn.status_code == 200, ok_conn.text
        acct = ok_conn.json()["data"]
        assert acct["platform_account_id"] == "-100777888999"

        # Private bot chat verification
        priv_chal = await client.post(
            "/api/v1/connections/telegram/challenge",
            headers=headers,
            json={"chat_id": "555111222"},
        )
        priv_code = priv_chal.json()["data"]["verification_code"]
        redis_client = get_redis_manager().get_async_client()
        await redis_client.lpush("tg:verify_msg:555111222", priv_code)
        priv_conn = await client.post(
            "/api/v1/connections/telegram/connect",
            headers=headers,
            json={"chat_id": "555111222", "verification_code": priv_code},
        )
        assert priv_conn.status_code == 200
        assert priv_conn.json()["data"]["account_type"] == AccountType.TELEGRAM_PRIVATE.value

    # 2. Adapter formats: HTML escaping, photo, video, document, audio, and album multi-ID
    tg_calls: list[tuple[str, dict[str, Any]]] = []

    def _fake_tg_sync_post(self: Any, url: str, *args: Any, **kwargs: Any) -> MagicMock:
        method = url.rsplit("/", 1)[-1]
        payload = kwargs.get("json") or {}
        tg_calls.append((method, payload))
        if method == "sendMediaGroup":
            return _mock_response(
                200,
                {
                    "ok": True,
                    "result": [
                        {"message_id": 501},
                        {"message_id": 502},
                        {"message_id": 503},
                    ],
                },
            )
        if method == "deleteMessage":
            return _mock_response(200, {"ok": True, "result": True})
        return _mock_response(200, {"ok": True, "result": {"message_id": 401}})

    tg = TelegramAdapter()
    with patch("httpx.Client.post", new=_fake_tg_sync_post), patch(
        "httpx.Client.get", return_value=_mock_response(200, content=b"tg-media-bytes")
    ):
        txt_res = tg.publish_post_sync(
            access_token="bot_token",
            account={"platform_account_id": "-100777888999", "username": "socialsphere_channel"},
            snapshot={"caption": "Alert <script>alert(1)</script> & 100%", "parse_mode": "HTML"},
            uploaded_media=[],
        )
        assert txt_res.success is True
        assert "&lt;script&gt;alert(1)&lt;/script&gt; &amp; 100%" in tg_calls[0][1]["text"]

        for m_items in [
            [{"media_type": "image", "download_url": "https://cdn.test/1.jpg", "filename": "1.jpg"}],
            [{"media_type": "video", "download_url": "https://cdn.test/v.mp4", "filename": "v.mp4"}],
            [{"media_type": "document", "download_url": "https://cdn.test/f.pdf", "filename": "f.pdf"}],
            [{"media_type": "audio", "download_url": "https://cdn.test/s.mp3", "filename": "s.mp3"}],
            [
                {"media_type": "image", "download_url": "https://cdn.test/1.jpg", "filename": "1.jpg"},
                {"media_type": "image", "download_url": "https://cdn.test/2.jpg", "filename": "2.jpg"},
                {"media_type": "video", "download_url": "https://cdn.test/3.mp4", "filename": "3.mp4"},
            ],
        ]:
            out = tg.publish_post_sync(
                access_token="bot_token",
                account={"platform_account_id": "-100777888999", "username": "socialsphere_channel"},
                snapshot={"caption": "Telegram check", "parse_mode": "HTML"},
                uploaded_media=m_items,
            )
            assert out.success is True

    assert [c[0] for c in tg_calls] == [
        "sendMessage",
        "sendPhoto",
        "sendVideo",
        "sendDocument",
        "sendAudio",
        "sendMediaGroup",
    ]

    # 3. End-to-end API Album publish + Webhook reactions + Multi-ID deletion + Bot demotion
    img1 = await _seed_media_doc(
        user_id=user["user"]["id"], media_type=MediaType.IMAGE, filename="a1.jpg", mime_type="image/jpeg"
    )
    img2 = await _seed_media_doc(
        user_id=user["user"]["id"], media_type=MediaType.IMAGE, filename="a2.jpg", mime_type="image/jpeg"
    )
    post_res = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={"description": "Album drop", "media_ids": [img1, img2], "target_account_ids": [acct["id"]]},
    )
    assert post_res.status_code == 201
    p_doc = post_res.json()["data"]

    tg_calls.clear()
    with patch("httpx.Client.post", new=_fake_tg_sync_post):
        pub_res = await client.post(
            f"/api/v1/posts/{p_doc['id']}/publish",
            headers=headers,
            json={"confirm_publish": True, "expected_version": p_doc["version"]},
        )
        assert pub_res.status_code == 202

    hist = (await client.get("/api/v1/history?platform=telegram", headers=headers)).json()["data"]["items"]
    assert len(hist) == 1
    tg_pub = hist[0]
    assert tg_pub["provider_ids"]["message_ids"] == ["501", "502", "503"]

    # Webhook reaction update & insights check
    with patch.object(get_settings(), "TELEGRAM_WEBHOOK_SECRET", "tg_secret_456"):
        rx_wh = await client.post(
            "/api/v1/webhooks/telegram",
            json={
                "update_id": 2002,
                "message_reaction_count": {
                    "chat": {"id": -100777888999},
                    "message_id": 501,
                    "reactions": [
                        {"type": {"type": "emoji", "emoji": "👍"}, "total_count": 12},
                        {"type": {"type": "emoji", "emoji": "🔥"}, "total_count": 5},
                    ],
                },
            },
            headers={"X-Telegram-Bot-Api-Secret-Token": "tg_secret_456"},
        )
        assert rx_wh.status_code == 200

    ins = (
        await client.get(f"/api/v1/history/{tg_pub['publication_id']}/insights", headers=headers)
    ).json()["data"]
    assert ins["telegram_details"]["reactions_total"] == 17
    assert ins["telegram_details"]["reactions"]["👍"] == 12
    assert "does not expose historical post views" in ins["telegram_details"]["bot_api_limitation_note"]

    # Delete album across all 3 Telegram message IDs
    tg_calls.clear()
    with patch("httpx.Client.post", new=_fake_tg_sync_post):
        del_res = await client.delete(
            f"/api/v1/history/{tg_pub['publication_id']}?mode=delete_from_social&confirm=true",
            headers=headers,
        )
        assert del_res.status_code == 200
    assert [c[1]["message_id"] for c in tg_calls if c[0] == "deleteMessage"] == [501, 502, 503]

    # Bot permission removal via my_chat_member updates account status
    with patch.object(get_settings(), "TELEGRAM_WEBHOOK_SECRET", "tg_secret_456"):
        demote = await client.post(
            "/api/v1/webhooks/telegram",
            json={
                "update_id": 2003,
                "my_chat_member": {
                    "chat": {"id": -100777888999, "type": "channel"},
                    "new_chat_member": {"status": "left", "user": {"id": 999999999, "is_bot": True}},
                },
            },
            headers={"X-Telegram-Bot-Api-Secret-Token": "tg_secret_456"},
        )
        assert demote.status_code == 200
    db = get_db_manager().get_async_db()
    updated_tg_acct = await db[Collections.SOCIAL_ACCOUNTS].find_one({"_id": to_object_id(acct["id"])})
    assert updated_tg_acct is not None
    assert updated_tg_acct["status"] == ConnectionStatus.ERROR.value


# ============================================================================
# 3. LINKEDIN OAUTH, PUBLISHING (TEXT/IMG/MULTI/VIDEO/DOC), ANALYTICS, DELETE
# ============================================================================


@pytest.mark.asyncio
async def test_linkedin_oauth_publish_document_video_analytics_and_delete(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="li_user@example.com")
    headers = user["headers"]

    # 1. Start OAuth & verify state + scopes (default: openid profile email w_member_social)
    start_res = await client.get("/api/v1/connections/linkedin/authorize", headers=headers)
    assert start_res.status_code == 200
    auth_url = start_res.json()["data"]["authorization_url"]
    assert "w_member_social" in auth_url
    state_param = [p.split("=")[1] for p in auth_url.split("?")[1].split("&") if p.startswith("state=")][0]

    with patch.object(
        LinkedInAdapter,
        "exchange_authorization_code",
        return_value=OAuthTokenBundle(
            access_token="li_tok_123",
            expires_at=utc_now() + timedelta(days=60),
            scopes=["openid", "profile", "email", "w_member_social"],
        ),
    ), patch.object(
        LinkedInAdapter,
        "fetch_available_accounts",
        return_value=[
            SocialProfileCandidate(
                platform_account_id="urn:li:person:ABC123",
                username="jane-doe",
                display_name="Jane Doe",
                account_type=AccountType.LINKEDIN_PERSON,
                metadata={"scopes": ["openid", "profile", "w_member_social"]},
            )
        ],
    ):
        cb_res = await client.get(
            f"/api/v1/connections/linkedin/callback?code=CODE_1&state={state_param}",
        )
        assert cb_res.status_code in (200, 302, 307)

    # Seed an Organization account as well for testing Org Page publishing & analytics
    org_acct_id = await _seed_account(
        user_id=user["user"]["id"],
        platform=SocialPlatform.LINKEDIN,
        account_type=AccountType.LINKEDIN_ORGANIZATION,
        platform_account_id="urn:li:organization:998877",
        username="acme-corp",
        display_name="Acme Corp",
        access_token="li_org_token_999",
        scopes=["openid", "profile", "w_member_social", "w_organization_social", "r_organization_social"],
    )

    # 2. Adapter-level LinkedIn text, single image, carousel, video (polling AVAILABLE), document
    li = LinkedInAdapter()
    li_posts: list[dict[str, Any]] = []
    poll_count = 0

    def _li_sync_post(self: Any, url: str, *args: Any, **kwargs: Any) -> MagicMock:
        if "action=initializeUpload" in url:
            if "/rest/images" in url:
                return _mock_response(200, {"value": {"uploadUrl": "https://upload.li/img", "image": "urn:li:image:IMG1"}})
            if "/rest/videos" in url:
                return _mock_response(
                    200,
                    {
                        "value": {
                            "video": "urn:li:video:VID1",
                            "uploadInstructions": [{"uploadUrl": "https://upload.li/vid"}],
                            "uploadToken": "tok_v",
                        }
                    },
                )
            if "/rest/documents" in url:
                return _mock_response(200, {"value": {"uploadUrl": "https://upload.li/doc", "document": "urn:li:document:DOC1"}})
        if "action=finalizeUpload" in url:
            return _mock_response(200, {})
        if "/rest/posts" in url:
            li_posts.append(kwargs.get("json") or {})
            return _mock_response(201, payload={}, headers={"x-restli-id": f"urn:li:share:{1000 + len(li_posts)}"})
        return _mock_response(200, {})

    def _li_sync_put(self: Any, url: str, *args: Any, **kwargs: Any) -> MagicMock:
        return _mock_response(200, payload={}, headers={"etag": '"etag1"'})

    def _li_sync_get(self: Any, url: str, *args: Any, **kwargs: Any) -> MagicMock:
        nonlocal poll_count
        if "/rest/videos/" in url or "/rest/documents/" in url:
            poll_count += 1
            return _mock_response(200, {"status": "AVAILABLE"})
        return _mock_response(200, content=b"%PDF-1.4\nhello")

    with patch("httpx.Client.post", new=_li_sync_post), patch(
        "httpx.Client.put", new=_li_sync_put
    ), patch("httpx.Client.get", new=_li_sync_get):
        # Text
        r1 = li.publish_post_sync(
            access_token="t",
            account={"platform_account_id": "urn:li:person:ABC123"},
            snapshot={"caption": "Hello network"},
            uploaded_media=[],
        )
        assert r1.success and r1.external_post_id == "urn:li:share:1001"
        # Multi-image carousel
        up_imgs = li.upload_media_sync(
            access_token="t",
            account={"platform_account_id": "urn:li:person:ABC123"},
            media_items=[
                {"media_type": "image", "download_url": "https://cdn.test/1.jpg", "filename": "1.jpg", "mime_type": "image/jpeg"},
                {"media_type": "image", "download_url": "https://cdn.test/2.jpg", "filename": "2.jpg", "mime_type": "image/jpeg"},
            ],
        )
        r2 = li.publish_post_sync(
            access_token="t",
            account={"platform_account_id": "urn:li:person:ABC123"},
            snapshot={"caption": "Slides"},
            uploaded_media=up_imgs,
        )
        assert r2.success and "multiImage" in li_posts[-1]["content"]
        # Video with polling
        up_vid = li.upload_media_sync(
            access_token="t",
            account={"platform_account_id": "urn:li:organization:998877"},
            media_items=[
                {"media_type": "video", "download_url": "https://cdn.test/v.mp4", "filename": "v.mp4", "mime_type": "video/mp4"}
            ],
        )
        r3 = li.publish_post_sync(
            access_token="t",
            account={"platform_account_id": "urn:li:organization:998877"},
            snapshot={"caption": "Launch video"},
            uploaded_media=up_vid,
        )
        assert r3.success and poll_count >= 1
        # Document post
        up_doc = li.upload_media_sync(
            access_token="t",
            account={"platform_account_id": "urn:li:organization:998877"},
            media_items=[
                {"media_type": "document", "download_url": "https://cdn.test/rep.pdf", "filename": "rep.pdf", "mime_type": "application/pdf"}
            ],
        )
        r4 = li.publish_post_sync(
            access_token="t",
            account={"platform_account_id": "urn:li:organization:998877"},
            snapshot={"caption": "Annual Report", "title": "2026 Report", "content_type": "document"},
            uploaded_media=up_doc,
        )
        assert r4.success and li_posts[-1]["content"]["media"]["id"] == "urn:li:document:DOC1"

    # 3. Analytics: Personal post unsupported notice vs Org Page real stats
    personal_analytics = await li.fetch_analytics(
        access_token="t",
        external_post_id="urn:li:share:1001",
        account={"platform_account_id": "urn:li:person:ABC123", "scopes": ["w_member_social"]},
    )
    assert personal_analytics.supported is False
    assert "w_member_social" in (personal_analytics.unsupported_reason or "")

    async def _li_org_stats_get(self: Any, url: str, *args: Any, **kwargs: Any) -> Any:
        url_str = str(url)
        if url_str.startswith("/api/") or "testserver" in url_str:
            return await _ORIG_ASYNC_GET(self, url, *args, **kwargs)
        return _mock_response(
            200,
            {
                "elements": [
                    {
                        "totalShareStatistics": {
                            "impressionCount": 1450,
                            "uniqueImpressionsCount": 980,
                            "likeCount": 42,
                            "commentCount": 7,
                            "shareCount": 5,
                            "clickCount": 31,
                            "engagement": 0.058,
                        }
                    }
                ]
            },
        )

    with patch("httpx.AsyncClient.get", new=_li_org_stats_get):
        org_analytics = await li.fetch_analytics(
            access_token="t",
            external_post_id="urn:li:share:1003",
            account={
                "platform_account_id": "urn:li:organization:998877",
                "account_type": AccountType.LINKEDIN_ORGANIZATION.value,
                "scopes": ["w_organization_social", "r_organization_social"],
            },
        )
        assert org_analytics.supported is True
        assert org_analytics.impressions == 1450
        assert org_analytics.likes == 42
        assert org_analytics.comments == 7

    # 4. Organization post publish + Insights API + Deletion API
    doc_media = await _seed_media_doc(
        user_id=user["user"]["id"],
        media_type=MediaType.DOCUMENT,
        filename="deck.pdf",
        mime_type="application/pdf",
    )
    org_post = (
        await client.post(
            "/api/v1/posts",
            headers=headers,
            json={"description": "Q4 Deck", "media_ids": [doc_media], "target_account_ids": [org_acct_id]},
        )
    ).json()["data"]

    with patch("httpx.Client.post", new=_li_sync_post), patch(
        "httpx.Client.put", new=_li_sync_put
    ), patch("httpx.Client.get", new=_li_sync_get):
        pub_res = await client.post(
            f"/api/v1/posts/{org_post['id']}/publish",
            headers=headers,
            json={"confirm_publish": True, "expected_version": org_post["version"]},
        )
        assert pub_res.status_code == 202

    hist_li = (
        await client.get(f"/api/v1/history?platform=linkedin&account_id={org_acct_id}", headers=headers)
    ).json()["data"]["items"]
    assert len(hist_li) == 1
    li_pub_id = hist_li[0]["publication_id"]
    assert hist_li[0]["linkedin_details"]["is_organization"] is True

    with patch("httpx.AsyncClient.get", new=_li_org_stats_get):
        ins_li = (
            await client.get(f"/api/v1/history/{li_pub_id}/insights", headers=headers)
        ).json()["data"]
        assert ins_li["overview"]["impressions"] == 1450
        assert ins_li["engagement"]["likes"] == 42

    deleted_urls: list[str] = []

    def _li_sync_delete(self: Any, url: str, *args: Any, **kwargs: Any) -> MagicMock:
        deleted_urls.append(url)
        return _mock_response(204, payload={})

    with patch("httpx.Client.delete", new=_li_sync_delete):
        del_li = await client.delete(
            f"/api/v1/history/{li_pub_id}?mode=delete_from_social&confirm=true",
            headers=headers,
        )
        assert del_li.status_code == 200
    assert any("rest/posts/" in u for u in deleted_urls)


# ============================================================================
# 4. DISCONNECT PRESERVATION, RECONNECT & SWAGGER CHECK
# ============================================================================


@pytest.mark.asyncio
async def test_disconnect_preserves_history_and_swagger_docs_complete(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="disconnect_qa@example.com")
    headers = user["headers"]

    tg_id = await _seed_account(
        user_id=user["user"]["id"],
        platform=SocialPlatform.TELEGRAM,
        account_type=AccountType.TELEGRAM_CHANNEL,
        platform_account_id="-10011223344",
        username="chan_keep",
        display_name="Keep Channel",
        access_token="bot_tok",
    )
    post = (
        await client.post(
            "/api/v1/posts",
            headers=headers,
            json={"description": "Preserved history message", "target_account_ids": [tg_id]},
        )
    ).json()["data"]

    with patch("httpx.Client.post", return_value=_mock_response(200, {"ok": True, "result": {"message_id": 91}})):
        await client.post(
            f"/api/v1/posts/{post['id']}/publish",
            headers=headers,
            json={"confirm_publish": True, "expected_version": post["version"]},
        )

    # Disconnect preserves history record
    disc = await client.delete(f"/api/v1/connections/{tg_id}", headers=headers)
    assert disc.status_code == 200

    hist = (await client.get("/api/v1/history?platform=telegram", headers=headers)).json()["data"]["items"]
    assert len(hist) == 1
    assert hist[0]["account_disconnected"] is True

    # Swagger OpenAPI schema includes all new endpoints & filters cleanly
    openapi = (await client.get("/openapi.json")).json()
    paths = openapi["paths"]
    assert "/api/v1/connections/whatsapp/templates" in paths
    assert "/api/v1/connections/telegram/webhook" in paths
    assert "/api/v1/connections/telegram/{account_id}/avatar" in paths
    assert "/api/v1/webhooks/whatsapp" in paths
    assert "/api/v1/webhooks/telegram" in paths
    assert "/api/v1/history" in paths
    hist_params = [p["name"] for p in paths["/api/v1/history"]["get"]["parameters"]]
    assert "account_id" in hist_params
    assert "content_type" in hist_params


# ============================================================================
# 5. LINKEDIN PERSONAL VS ORG CAPABILITIES, REPAIR & SIMULTANEOUS PUBLISH
# ============================================================================


@pytest.mark.asyncio
async def test_linkedin_personal_profile_repair_validation_and_simultaneous_fb_publish(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="li_personal_fix@example.com")
    headers = user["headers"]

    # 1. Verify OAuth token exchange parses comma-separated LinkedIn scopes & never puts email in username
    li = LinkedInAdapter()

    async def _mock_li_token_and_info_post(self: Any, url: str, *args: Any, **kwargs: Any) -> MagicMock:
        return _mock_response(
            200,
            {
                "access_token": "tok_li_member_only",
                "expires_in": 5184000,
                "scope": "email,openid,profile,w_member_social",
            },
        )

    async def _mock_li_userinfo_get(self: Any, url: str, *args: Any, **kwargs: Any) -> Any:
        if str(url).startswith("/api/") or "testserver" in str(url):
            return await _ORIG_ASYNC_GET(self, url, *args, **kwargs)
        return _mock_response(
            200,
            {
                "sub": "NioNY_k_ej",
                "name": "Boppudi Santhosh",
                "email": "boppudisanthosh44@gmail.com",
            },
        )

    with patch("httpx.AsyncClient.post", new=_mock_li_token_and_info_post), patch(
        "httpx.AsyncClient.get", new=_mock_li_userinfo_get
    ):
        bundle = await li.exchange_authorization_code(
            code="auth_code", redirect_uri="http://localhost:8000/api/v1/connections/linkedin/callback"
        )
        assert bundle.scopes == ["email", "openid", "profile", "w_member_social"]
        cand = await li.fetch_account_profile(bundle.access_token)
        assert cand.platform_account_id == "urn:li:person:NioNY_k_ej"
        assert cand.account_type == AccountType.LINKEDIN_PERSON
        assert "@" not in cand.username

    # 2. Seed an existing legacy/broken personal LinkedIn record (comma-joined scopes + email username)
    broken_li_id = await _seed_account(
        user_id=user["user"]["id"],
        platform=SocialPlatform.LINKEDIN,
        account_type=AccountType.LINKEDIN_PERSON,
        platform_account_id="urn:li:person:NioNY_k_ej",
        username="boppudisanthosh44@gmail.com",
        display_name="Boppudi Santhosh",
        access_token="tok_li_member_only",
        scopes=["email,openid,profile,w_member_social"],
        metadata={"sub": "NioNY_k_ej"},
    )

    # Listing connections auto-repairs scopes and email username, and marks can_publish=True with NO org error note
    list_res = await client.get("/api/v1/connections?platform=linkedin", headers=headers)
    assert list_res.status_code == 200, list_res.text
    repaired_acct = list_res.json()["data"][0]
    assert repaired_acct["id"] == broken_li_id
    assert repaired_acct["account_type"] == "linkedin_person"
    assert repaired_acct["platform_account_id"] == "urn:li:person:NioNY_k_ej"
    assert "@" not in repaired_acct["username"]
    assert repaired_acct["scopes"] == ["email", "openid", "profile", "w_member_social"]
    caps = repaired_acct["account_capabilities"]
    assert caps["can_publish"] is True
    assert caps["eligibility_status"] == "supported"
    assert caps["missing_permissions"] == []
    assert not any("organization page publishing" in n.lower() for n in caps["notes"])

    # 3. Organization Page WITHOUT Community Management API scope MUST remain blocked; email author ID MUST be rejected
    org_blocked_id = await _seed_account(
        user_id=user["user"]["id"],
        platform=SocialPlatform.LINKEDIN,
        account_type=AccountType.LINKEDIN_ORGANIZATION,
        platform_account_id="urn:li:organization:556677",
        username="org-556677",
        display_name="Unapproved Org",
        access_token="tok_li_member_only",
        scopes=["email", "openid", "profile", "w_member_social"],
        metadata={"organization_urn": "urn:li:organization:556677", "org_role": "ADMINISTRATOR"},
    )
    all_conns = (await client.get("/api/v1/connections?platform=linkedin", headers=headers)).json()["data"]
    org_acct = [a for a in all_conns if a["id"] == org_blocked_id][0]
    assert org_acct["account_capabilities"]["can_publish"] is False
    assert "w_organization_social" in org_acct["account_capabilities"]["missing_permissions"]

    email_errs, _ = li.validate_post(
        variant={"caption": "Test"},
        media_items=[],
        account={
            "account_type": AccountType.LINKEDIN_PERSON.value,
            "platform_account_id": "boppudisanthosh44@gmail.com",
            "scopes": ["w_member_social"],
        },
    )
    assert any("email" in e.lower() or "author urn" in e.lower() for e in email_errs)

    # 4. Simultaneous Facebook Page + Personal LinkedIn Profile publishing
    fb_id = await _seed_account(
        user_id=user["user"]["id"],
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        platform_account_id="fb_page_101",
        username="test_fb_page",
        display_name="Test FB Page",
        access_token="fb_tok_123",
        scopes=["pages_manage_posts", "pages_read_engagement"],
    )

    post_res = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "description": "Simultaneous Personal LinkedIn + Facebook update",
            "target_account_ids": [broken_li_id, fb_id],
        },
    )
    assert post_res.status_code == 201, post_res.text
    post_doc = post_res.json()["data"]

    val_res = await client.post(f"/api/v1/posts/{post_doc['id']}/validate", headers=headers)
    assert val_res.status_code == 200, val_res.text
    assert val_res.json()["data"]["all_valid"] is True

    from app.integrations.base import PublishOutcome

    def _fake_fb_pub(self: Any, **kwargs: Any) -> PublishOutcome:
        return PublishOutcome(
            success=True,
            external_post_id="fb_post_789",
            external_post_url="https://www.facebook.com/fb_post_789",
            http_status=200,
        )

    def _fake_li_post(self: Any, url: str, *args: Any, **kwargs: Any) -> MagicMock:
        payload = kwargs.get("json") or {}
        assert payload["author"] == "urn:li:person:NioNY_k_ej"
        return _mock_response(201, payload={}, headers={"x-restli-id": "urn:li:share:777888999"})

    with patch("app.integrations.facebook.adapter.FacebookAdapter.publish_post_sync", new=_fake_fb_pub), patch(
        "httpx.Client.post", new=_fake_li_post
    ):
        pub_res = await client.post(
            f"/api/v1/posts/{post_doc['id']}/publish",
            headers=headers,
            json={"confirm_publish": True, "expected_version": post_doc["version"]},
        )
        assert pub_res.status_code == 202, pub_res.text

    status_res = (await client.get(f"/api/v1/posts/{post_doc['id']}/status", headers=headers)).json()["data"]
    assert status_res["post_status"] == PostStatus.PUBLISHED.value
    assert status_res["completed_jobs"] == 2

    li_hist = (
        await client.get(f"/api/v1/history?platform=linkedin&account_id={broken_li_id}", headers=headers)
    ).json()["data"]["items"]
    assert len(li_hist) == 1
    assert li_hist[0]["external_post_id"] == "urn:li:share:777888999"
    assert "linkedin.com/feed/update/" in (li_hist[0]["external_post_url"] or "")
    assert li_hist[0]["status"] == PublishJobStatus.PUBLISHED.value
    # Personal analytics unavailability must not mark published post as failed or block it
    ins_res = await client.get(f"/api/v1/history/{li_hist[0]['publication_id']}/insights", headers=headers)
    assert ins_res.status_code == 200
    assert ins_res.json()["data"]["linkedin_details"]["analytics_supported"] is False
