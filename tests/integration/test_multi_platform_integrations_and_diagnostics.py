import hashlib
import hmac
import io
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from app.core.config import get_settings
from app.core.database import Collections, get_db_manager, to_object_id
from app.enums.media import MediaType
from app.enums.post import PostStatus, PublishJobStatus
from app.enums.social import AccountType, SocialPlatform
from app.enums.user import UserRole
from app.integrations.base import PublishOutcome
from app.integrations.facebook.adapter import FacebookAdapter
from app.integrations.instagram.adapter import InstagramAdapter
from app.integrations.telegram.adapter import TelegramAdapter
from app.integrations.twitter.adapter import XAdapter
from app.integrations.whatsapp.adapter import WhatsAppAdapter
from app.integrations.youtube.adapter import YouTubeAdapter
from app.utils.time import utc_now
from httpx import AsyncClient
from PIL import Image
from tests.integration.test_posts_ai_and_publishing import _seed_connected_account


def _make_png_bytes(width: int = 24, height: int = 24) -> bytes:
    img = Image.new("RGB", (width, height), color=(15, 110, 210))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _mock_httpx_response(
    status_code: int,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = json.dumps(payload)
    resp.headers = httpx.Headers(headers or {})
    return resp


@pytest.mark.asyncio
async def test_integrations_health_and_unverified_and_unauth_guards(
    client: AsyncClient,
    verified_user_factory: Any,
) -> None:
    # Unauthenticated access rejected with 401
    assert (await client.get("/api/v1/integrations/health")).status_code == 401
    assert (
        await client.post("/api/v1/connections/telegram/challenge", json={"chat_id": "@mychan"})
    ).status_code == 401
    assert (await client.post("/api/v1/media/upload")).status_code == 401

    # Unverified user may inspect integration health, but cannot connect accounts or upload media
    unverified = await verified_user_factory(email="unverified_int@example.com", verified=False)
    health = await client.get("/api/v1/integrations/health", headers=unverified["headers"])
    assert health.status_code == 200
    ints = health.json()["data"]["integrations"]
    assert ints["pinterest"]["configured"] is False
    assert ints["pinterest"]["availability_status"] == "trial_access_pending"
    assert ints["telegram"]["configured"] is True

    # Ensure secrets are never exposed
    health_raw = health.text
    assert "test_bot_token_value" not in health_raw
    assert "wa_test_access_token_value" not in health_raw

    tg_blocked = await client.post(
        "/api/v1/connections/telegram/challenge",
        headers=unverified["headers"],
        json={"chat_id": "@mychan"},
    )
    assert tg_blocked.status_code == 403
    assert tg_blocked.json()["error"]["code"] == "EMAIL_NOT_VERIFIED"

    wa_blocked = await client.post(
        "/api/v1/connections/whatsapp/connect",
        headers=unverified["headers"],
        json={"phone_number_id": "123456", "access_token": "tok_" + "x" * 20},
    )
    assert wa_blocked.status_code == 403
    assert wa_blocked.json()["error"]["code"] == "EMAIL_NOT_VERIFIED"

    media_blocked = await client.post(
        "/api/v1/media/upload",
        headers=unverified["headers"],
        files={"file": ("tiny.png", _make_png_bytes(), "image/png")},
        data={"media_type": "image"},
    )
    assert media_blocked.status_code == 403
    assert media_blocked.json()["error"]["code"] == "EMAIL_NOT_VERIFIED"

    # Verified user checks individual health + Google alias
    verified = await verified_user_factory(email="verified_int@example.com")
    pin_health = await client.get("/api/v1/integrations/pinterest/health", headers=verified["headers"])
    assert pin_health.status_code == 200
    assert pin_health.json()["data"]["configured"] is False

    google_alias = await client.get("/api/v1/auth/google?redirect=false")
    assert google_alias.status_code == 200
    g_url = google_alias.json()["data"]["authorization_url"]
    assert "scope=openid+email+profile" in g_url
    assert "http%3A%2F%2Flocalhost%3A8000%2Fapi%2Fv1%2Fauth%2Fgoogle%2Fcallback" in g_url


@pytest.mark.asyncio
async def test_facebook_and_instagram_config_id_oauth_and_meta_error_guards(
    client: AsyncClient,
    verified_user_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await verified_user_factory(email="meta_tester@example.com")
    headers = user["headers"]

    # Facebook connect / authorize route (fallback scopes when FACEBOOK_CONFIG_ID empty)
    fb_conn = await client.get("/api/v1/connections/facebook/connect", headers=headers)
    assert fb_conn.status_code == 200
    assert "facebook.com/v22.0/dialog/oauth" in fb_conn.json()["data"]["authorization_url"]
    assert "pages_manage_posts" in fb_conn.json()["data"]["authorization_url"]

    # Facebook Login for Business uses config_id & override_default_response_type when FACEBOOK_CONFIG_ID is set
    from urllib.parse import parse_qs, urlparse

    from app.core.redis import get_redis_manager
    from app.services.token_service import TokenService

    monkeypatch.setenv("FACEBOOK_CONFIG_ID", "996584373177885")
    get_settings.cache_clear()
    try:
        fb_biz = await client.get("/api/v1/connections/facebook/authorize", headers=headers)
        assert fb_biz.status_code == 200, fb_biz.text
        fb_url = fb_biz.json()["data"]["authorization_url"]
        qs = parse_qs(urlparse(fb_url).query)
        assert qs["config_id"] == ["996584373177885"]
        assert qs["response_type"] == ["code"]
        assert qs["override_default_response_type"] == ["true"]
        assert qs["redirect_uri"] == ["http://localhost:8000/api/v1/connections/facebook/callback"]
        assert "scope" not in qs
        fb_state = qs["state"][0]

        # Full mocked Facebook callback: token exchange + fb_exchange_token + /me/permissions + /me/accounts
        _orig_async_get = httpx.AsyncClient.get

        async def _fake_fb_get(self_client: Any, url: str, **kwargs: Any) -> Any:
            if not str(url).startswith("https://graph.facebook.com"):
                return await _orig_async_get(self_client, url, **kwargs)
            params = kwargs.get("params") or {}
            if url.endswith("/oauth/access_token"):
                if params.get("grant_type") == "fb_exchange_token":
                    return _mock_httpx_response(
                        200, {"access_token": "fb_long_user_tok", "expires_in": 5184000}
                    )
                return _mock_httpx_response(
                    200, {"access_token": "fb_short_user_tok", "expires_in": 3600}
                )
            if url.endswith("/me/permissions"):
                return _mock_httpx_response(
                    200,
                    {
                        "data": [
                            {"permission": "pages_show_list", "status": "granted"},
                            {"permission": "pages_manage_posts", "status": "granted"},
                            {"permission": "pages_read_engagement", "status": "granted"},
                        ]
                    },
                )
            if url.endswith("/me/accounts"):
                return _mock_httpx_response(
                    200,
                    {
                        "data": [
                            {
                                "id": "fb_page_101",
                                "name": "Socialsphere Official",
                                "username": "socialsphereofficial",
                                "access_token": "fb_page_secret_101",
                                "picture": {"data": {"url": "https://cdn.example.com/p1.png"}},
                                "tasks": ["CREATE_CONTENT", "MANAGE"],
                            },
                            {
                                "id": "fb_page_202",
                                "name": "Socialsphere Lab",
                                "access_token": "fb_page_secret_202",
                                "tasks": ["CREATE_CONTENT"],
                            },
                        ]
                    },
                )
            return _mock_httpx_response(404, {"error": {"message": "Unknown"}})

        with patch("httpx.AsyncClient.get", new=_fake_fb_get):
            cb = await client.get(
                f"/api/v1/connections/facebook/callback?code=fb_code_abc&state={fb_state}"
            )
            assert cb.status_code == 200, cb.text
            cb_data = cb.json()["data"]
            assert cb_data["selection_required"] is True
            assert len(cb_data["available_accounts"]) == 2
            assert "fb_page_secret_101" not in cb.text
            assert "fb_long_user_tok" not in cb.text
            sel_tok = cb_data["selection_token"]

            # State replay fails 401
            assert (
                await client.get(
                    f"/api/v1/connections/facebook/callback?code=fb_code_abc&state={fb_state}"
                )
            ).status_code == 401

        # Select primary Page and verify encrypted storage + post publishing
        sel_resp = await client.post(
            "/api/v1/connections/facebook/select-accounts",
            headers=headers,
            json={"selection_token": sel_tok, "platform_account_ids": ["fb_page_101"]},
        )
        assert sel_resp.status_code == 200, sel_resp.text
        connected = sel_resp.json()["data"][0]
        assert connected["platform_account_id"] == "fb_page_101"
        assert "pages_manage_posts" in connected["scopes"]
        assert "fb_page_secret_101" not in sel_resp.text

        db = get_db_manager().get_async_db()
        oauth_doc = await db[Collections.OAUTH_CONNECTIONS].find_one(
            {"platform": "facebook", "user_id": to_object_id(user["user"]["id"])}
        )
        assert oauth_doc is not None
        assert (
            TokenService(redis_mgr=get_redis_manager()).decrypt_token(
                oauth_doc["access_token_encrypted"]
            )
            == "fb_page_secret_101"
        )

        # End-to-end draft -> publish to connected Facebook Page (mocked Meta Graph post)
        fb_draft = await client.post(
            "/api/v1/posts",
            headers=headers,
            json={
                "description": "Facebook Login for Business post test",
                "target_account_ids": [connected["id"]],
            },
        )
        assert fb_draft.status_code == 201
        fb_post_id = fb_draft.json()["data"]["id"]

        with patch(
            "httpx.Client.post",
            return_value=_mock_httpx_response(200, {"id": "fb_page_101_98765"}),
        ):
            fb_pub = await client.post(
                f"/api/v1/posts/{fb_post_id}/publish",
                headers=headers,
                json={"platforms": ["facebook"], "publish_now": True},
            )
            assert fb_pub.status_code == 202, fb_pub.text

        fb_st = await client.get(f"/api/v1/posts/{fb_post_id}/status", headers=headers)
        assert fb_st.status_code == 200
        assert fb_st.json()["data"]["post_status"] == PostStatus.PUBLISHED.value
        assert fb_st.json()["data"]["jobs"][0]["external_post_id"] == "fb_page_101_98765"
    finally:
        monkeypatch.setenv("FACEBOOK_CONFIG_ID", "")
        get_settings.cache_clear()

    # Instagram Unified Login uses https://www.facebook.com/dialog/oauth + /me/assigned_instagram_accounts (no Facebook Page required)
    monkeypatch.setenv("INSTAGRAM_CONFIG_ID", "1765908574866163")
    get_settings.cache_clear()
    try:
        ig_auth = await client.get("/api/v1/connections/instagram/authorize", headers=headers)
        assert ig_auth.status_code == 200, ig_auth.text
        ig_url = ig_auth.json()["data"]["authorization_url"]
        ig_parsed = urlparse(ig_url)
        assert f"{ig_parsed.scheme}://{ig_parsed.netloc}{ig_parsed.path}" == "https://www.facebook.com/dialog/oauth"
        ig_qs = parse_qs(ig_parsed.query)
        assert ig_qs["client_id"] == ["ig_test_app"]
        assert ig_qs["config_id"] == ["1765908574866163"]
        assert ig_qs["display"] == ["popup"]
        assert ig_qs["override_default_response_type"] == ["true"]
        assert ig_qs["redirect_uri"] == ["http://localhost:8000/api/v1/connections/instagram/callback"]
        assert ig_qs["response_type"] == ["code"]
        assert ig_qs["prompt"] == ["login"]
        assert "scope" not in ig_qs
        ig_state = ig_qs["state"][0]
        assert ig_state and ig_state != "<STATE>"

        async def _fake_ig_get(self_client: Any, url: str, **kwargs: Any) -> Any:
            if not str(url).startswith("https://graph.facebook.com"):
                return await _orig_async_get(self_client, url, **kwargs)
            if url.endswith("/oauth/access_token"):
                # Unified Login SUAT may omit expires_in (non-expiring token)
                return _mock_httpx_response(200, {"access_token": "ig_unified_suat_secret"})
            if url.endswith("/me/permissions"):
                return _mock_httpx_response(
                    200,
                    {
                        "data": [
                            {"permission": "instagram_basic", "status": "granted"},
                            {"permission": "instagram_content_publish", "status": "granted"},
                        ]
                    },
                )
            if url.endswith("/me/assigned_instagram_accounts"):
                return _mock_httpx_response(
                    200,
                    {
                        "data": [
                            {
                                "id": "ig_unified_901",
                                "username": "socialsphere_ig",
                                "name": "Socialsphere IG",
                                "profile_picture_url": "https://cdn.example.com/ig.png",
                            }
                        ]
                    },
                )
            if url.endswith("/me/accounts"):
                raise AssertionError("Unified Login must not require /me/accounts Facebook Pages!")
            return _mock_httpx_response(404, {"error": {"message": "Unknown"}})

        with patch("httpx.AsyncClient.get", new=_fake_ig_get):
            ig_cb = await client.get(
                f"/api/v1/connections/instagram/callback?code=ig_code_unified&state={ig_state}"
            )
            assert ig_cb.status_code == 200, ig_cb.text
            ig_cb_data = ig_cb.json()["data"]
            assert ig_cb_data["selection_required"] is False
            assert len(ig_cb_data["connected_accounts"]) == 1
            assert ig_cb_data["connected_accounts"][0]["platform"] == "instagram"
            assert ig_cb_data["connected_accounts"][0]["platform_account_id"] == "ig_unified_901"
            assert "ig_unified_suat_secret" not in ig_cb.text

            # Consumed OAuth state cannot be replayed
            assert (
                await client.get(
                    f"/api/v1/connections/instagram/callback?code=ig_code_unified&state={ig_state}"
                )
            ).status_code == 401

        # Verify Instagram account & encrypted SUAT stored separately from Facebook Page connection
        ig_oauth = await db[Collections.OAUTH_CONNECTIONS].find_one(
            {"platform": "instagram", "user_id": to_object_id(user["user"]["id"])}
        )
        assert ig_oauth is not None
        assert ig_oauth["token_expires_at"] is None
        assert (
            TokenService(redis_mgr=get_redis_manager()).decrypt_token(
                ig_oauth["access_token_encrypted"]
            )
            == "ig_unified_suat_secret"
        )

        # Frontend popup OAuth flow redirects callback success & errors back to /connections/callback
        ig_fe_auth = await client.post(
            "/api/v1/connections/instagram/authorize",
            headers=headers,
            json={"redirect_path": "/connections/callback", "redirect_to_frontend": True},
        )
        assert ig_fe_auth.status_code == 200, ig_fe_auth.text
        fe_state = parse_qs(urlparse(ig_fe_auth.json()["data"]["authorization_url"]).query)["state"][0]
        with patch("httpx.AsyncClient.get", new=_fake_ig_get):
            fe_cb = await client.get(
                f"/api/v1/connections/instagram/callback?code=ig_code_fe&state={fe_state}",
                follow_redirects=False,
            )
        assert fe_cb.status_code == 302, fe_cb.text
        fe_loc = urlparse(fe_cb.headers["location"])
        fe_qs = parse_qs(fe_loc.query)
        assert f"{fe_loc.scheme}://{fe_loc.netloc}{fe_loc.path}" == "http://localhost:3000/connections/callback"
        assert fe_qs["status"] == ["success"]
        assert fe_qs["provider"] == ["instagram"]
        assert fe_qs["selection_required"] == ["false"]

        ig_fe_err_auth = await client.post(
            "/api/v1/connections/instagram/authorize",
            headers=headers,
            json={"redirect_path": "/connections/callback", "redirect_to_frontend": True},
        )
        err_state = parse_qs(urlparse(ig_fe_err_auth.json()["data"]["authorization_url"]).query)["state"][0]
        fe_err_cb = await client.get(
            f"/api/v1/connections/instagram/callback?error=access_denied&state={err_state}",
            follow_redirects=False,
        )
        assert fe_err_cb.status_code == 302, fe_err_cb.text
        fe_err_loc = urlparse(fe_err_cb.headers["location"])
        fe_err_qs = parse_qs(fe_err_loc.query)
        assert f"{fe_err_loc.scheme}://{fe_err_loc.netloc}{fe_err_loc.path}" == "http://localhost:3000/connections/callback"
        assert fe_err_qs["status"] == ["error"]
        assert fe_err_qs["provider"] == ["instagram"]
        assert "access_denied" in fe_err_qs["error"][0]

        # Missing INSTAGRAM_CONFIG_ID refuses silently falling back to Facebook Login scopes
        monkeypatch.setenv("INSTAGRAM_CONFIG_ID", "")
        get_settings.cache_clear()
        ig_unconf = await client.get("/api/v1/connections/instagram/authorize", headers=headers)
        assert ig_unconf.status_code == 503
        assert ig_unconf.json()["error"]["code"] == "PROVIDER_UNCONFIGURED"
    finally:
        monkeypatch.setenv("INSTAGRAM_CONFIG_ID", "ig_test_config_id")
        get_settings.cache_clear()

    # Facebook rejects localhost media URLs before hitting Meta Graph API
    fb_adapter = FacebookAdapter(get_settings())
    local_outcome = fb_adapter.publish_post_sync(
        access_token="fb_tok",
        account={"platform_account_id": "page_123"},
        snapshot={"caption": "Hi"},
        uploaded_media=[
            {"media_type": MediaType.IMAGE, "download_url": "http://localhost:8000/img.png"}
        ],
    )
    assert local_outcome.success is False
    assert local_outcome.error_code == "MEDIA_URL_NOT_PUBLIC"

    # Facebook maps Meta error 190 -> META_TOKEN_EXPIRED and 429 -> META_RATE_LIMITED
    with patch(
        "httpx.Client.post",
        return_value=_mock_httpx_response(
            401,
            {"error": {"code": 190, "message": "Invalid OAuth access token."}},
        ),
    ):
        expired = fb_adapter.publish_post_sync(
            access_token="bad_tok",
            account={"platform_account_id": "page_123"},
            snapshot={"caption": "Hi"},
            uploaded_media=[],
        )
        assert expired.success is False
        assert expired.error_code == "META_TOKEN_EXPIRED"
        assert expired.retryable is False

    # Instagram carousel polls video child containers before parent carousel + publish
    ig_adapter = InstagramAdapter(get_settings())
    local_ig = ig_adapter.publish_post_sync(
        access_token="ig_tok",
        account={"platform_account_id": "ig_1"},
        snapshot={"caption": "Carousel"},
        uploaded_media=[
            {"media_type": MediaType.IMAGE, "download_url": "http://127.0.0.1:9000/a.png"}
        ],
    )
    assert local_ig.error_code == "MEDIA_URL_NOT_PUBLIC"

    post_calls: list[str] = []

    def _fake_ig_post(self_client: Any, url: str, **kwargs: Any) -> MagicMock:
        post_calls.append(url)
        if url.endswith("/media"):
            return _mock_httpx_response(200, {"id": f"container_{len(post_calls)}"})
        return _mock_httpx_response(200, {"id": "ig_published_999"})

    with (
        patch("httpx.Client.post", new=_fake_ig_post),
        patch.object(
            InstagramAdapter, "_poll_container_ready", return_value=(True, None)
        ) as poll_mock,
    ):
        car_out = ig_adapter.publish_post_sync(
            access_token="ig_tok",
            account={"platform_account_id": "ig_1"},
            snapshot={"caption": "Mixed Carousel"},
            uploaded_media=[
                {"media_type": MediaType.IMAGE, "download_url": "https://cdn.example.com/1.jpg"},
                {"media_type": MediaType.VIDEO, "download_url": "https://cdn.example.com/2.mp4"},
            ],
        )
        assert car_out.success is True
        assert car_out.external_post_id == "ig_published_999"
        # Polled both the video child container and the parent carousel container
        assert poll_mock.call_count == 2


@pytest.mark.asyncio
async def test_telegram_challenge_ownership_cross_user_conflict_and_publish(
    client: AsyncClient,
    verified_user_factory: Any,
) -> None:
    user_a = await verified_user_factory(email="tg_owner@example.com")
    user_b = await verified_user_factory(email="tg_other@example.com")

    me_payload = {"ok": True, "result": {"id": 999999999, "is_bot": True, "username": "SocialsphereTestBot"}}
    chat_payload = {
        "ok": True,
        "result": {
            "id": -1005683367313,
            "type": "channel",
            "title": "Owner Test Channel",
            "username": "ownertestchan",
        },
    }

    with patch(
        "httpx.AsyncClient.get",
        new=AsyncMock(return_value=_mock_httpx_response(200, me_payload)),
    ):
        ch_resp = await client.post(
            "/api/v1/connections/telegram/challenge",
            headers=user_a["headers"],
            json={"chat_id": "@ownertestchan"},
        )
        assert ch_resp.status_code == 200, ch_resp.text
        vcode = ch_resp.json()["data"]["verification_code"]
        assert vcode.startswith("ss-tg-")
        assert "test_bot_token_value" not in ch_resp.text

    # Bot lacks can_post_messages -> rejected 403
    async def _get_no_rights(self_client: Any, url: str, **kwargs: Any) -> MagicMock:
        if url.endswith("/getMe"):
            return _mock_httpx_response(200, me_payload)
        if url.endswith("/getChat"):
            return _mock_httpx_response(200, chat_payload)
        if url.endswith("/getChatMember"):
            return _mock_httpx_response(
                200, {"ok": True, "result": {"status": "administrator", "can_post_messages": False}}
            )
        return _mock_httpx_response(200, {"ok": True, "result": []})

    with patch("httpx.AsyncClient.get", new=_get_no_rights):
        fail_rights = await client.post(
            "/api/v1/connections/telegram/connect",
            headers=user_a["headers"],
            json={"chat_id": "@ownertestchan", "verification_code": vcode},
        )
        assert fail_rights.status_code == 403

    # Full valid verification via channel_post update containing vcode
    async def _get_valid(self_client: Any, url: str, **kwargs: Any) -> MagicMock:
        if url.endswith("/getMe"):
            return _mock_httpx_response(200, me_payload)
        if url.endswith("/getChat"):
            return _mock_httpx_response(200, chat_payload)
        if url.endswith("/getChatMember"):
            return _mock_httpx_response(
                200, {"ok": True, "result": {"status": "administrator", "can_post_messages": True}}
            )
        if url.endswith("/getUpdates"):
            return _mock_httpx_response(
                200,
                {
                    "ok": True,
                    "result": [
                        {
                            "update_id": 101,
                            "channel_post": {
                                "message_id": 5,
                                "chat": {"id": -1005683367313},
                                "text": f"Verify {vcode}",
                            },
                        }
                    ],
                },
            )
        return _mock_httpx_response(404, {"ok": False})

    with patch("httpx.AsyncClient.get", new=_get_valid):
        conn_resp = await client.post(
            "/api/v1/connections/telegram/connect",
            headers=user_a["headers"],
            json={"chat_id": "@ownertestchan", "verification_code": vcode},
        )
        assert conn_resp.status_code == 200, conn_resp.text
        acct_data = conn_resp.json()["data"]
        assert acct_data["platform"] == "telegram"
        assert acct_data["platform_account_id"] == "-1005683367313"
        assert acct_data["account_type"] == AccountType.TELEGRAM_CHANNEL.value
        assert "test_bot_token_value" not in conn_resp.text

    # Consumed challenge replay fails
    replay = await client.post(
        "/api/v1/connections/telegram/connect",
        headers=user_a["headers"],
        json={"chat_id": "@ownertestchan", "verification_code": vcode},
    )
    assert replay.status_code == 401

    # User B cannot hijack the already-claimed numeric channel ID
    with patch(
        "httpx.AsyncClient.get",
        new=AsyncMock(return_value=_mock_httpx_response(200, me_payload)),
    ):
        hijack_ch = await client.post(
            "/api/v1/connections/telegram/challenge",
            headers=user_b["headers"],
            json={"chat_id": "-1005683367313"},
        )
        assert hijack_ch.status_code == 409

    # Owner status, accounts, test, and platform disconnect routes work; User B sees empty
    st_a = await client.get("/api/v1/connections/telegram/status", headers=user_a["headers"])
    assert st_a.status_code == 200 and st_a.json()["data"]["connected"] is True
    st_b = await client.get("/api/v1/connections/telegram/status", headers=user_b["headers"])
    assert st_b.status_code == 200 and st_b.json()["data"]["connected"] is False

    with patch("httpx.AsyncClient.get", new=_get_valid):
        test_a = await client.post("/api/v1/connections/telegram/test", headers=user_a["headers"])
        assert test_a.status_code == 200 and test_a.json()["data"]["all_valid"] is True

    # Test TelegramAdapter sendPhoto & 429 rate limit + token sanitization
    tg_adapter = TelegramAdapter(get_settings())
    with patch(
        "httpx.Client.post",
        return_value=_mock_httpx_response(200, {"ok": True, "result": {"message_id": 7788}}),
    ):
        sent = tg_adapter.publish_post_sync(
            access_token="telegram_bot_managed",
            account={"platform_account_id": "-1005683367313", "metadata": {"chat_username": "ownertestchan"}},
            snapshot={"caption": "SocialSphere API Integration Test"},
            uploaded_media=[{"media_type": MediaType.IMAGE, "download_url": "https://cdn.example.com/a.jpg"}],
        )
        assert sent.success is True
        assert sent.external_post_id == "7788"
        assert sent.external_post_url == "https://t.me/ownertestchan/7788"

    with patch(
        "httpx.Client.post",
        return_value=_mock_httpx_response(
            429,
            {"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 12}},
        ),
    ):
        limited = tg_adapter.publish_post_sync(
            access_token="telegram_bot_managed",
            account={"platform_account_id": "-1005683367313", "metadata": {}},
            snapshot={"caption": "Rate limit test"},
            uploaded_media=[],
        )
        assert limited.success is False
        assert limited.retryable is True
        assert limited.error_code == "TELEGRAM_RATE_LIMITED"
        assert limited.retry_after_seconds == 12

    del_a = await client.delete("/api/v1/connections/telegram", headers=user_a["headers"])
    assert del_a.status_code == 200
    assert del_a.json()["data"]["disconnected_count"] == 1


@pytest.mark.asyncio
async def test_whatsapp_cloud_api_onboarding_errors_and_webhook_delivery_status(
    client: AsyncClient,
    verified_user_factory: Any,
) -> None:
    user_a = await verified_user_factory(email="wa_user_a@example.com")
    user_b = await verified_user_factory(email="wa_user_b@example.com")

    async def _fake_wa_get(self_client: Any, url: str, **kwargs: Any) -> MagicMock:
        if "1536152552906521" in url:
            return _mock_httpx_response(
                200,
                {
                    "id": "1536152552906521",
                    "verified_name": "SocialSphere Test",
                    "display_phone_number": "+1 555-010-2020",
                    "quality_rating": "GREEN",
                },
            )
        return _mock_httpx_response(200, {"id": "1850846046937458", "name": "Test WABA"})

    with patch("httpx.AsyncClient.get", new=_fake_wa_get):
        conn = await client.post(
            "/api/v1/connections/whatsapp/connect",
            headers=user_a["headers"],
            json={
                "phone_number_id": "1536152552906521",
                "waba_id": "1850846046937458",
                "access_token": "EAA_test_user_token_" + "x" * 20,
            },
        )
        assert conn.status_code == 200, conn.text
        assert "EAA_test_user_token" not in conn.text

        # Cross-user claim rejected 409
        conflict = await client.post(
            "/api/v1/connections/whatsapp/connect",
            headers=user_b["headers"],
            json={
                "phone_number_id": "1536152552906521",
                "waba_id": "1850846046937458",
                "access_token": "EAA_other_user_token_" + "x" * 20,
            },
        )
        assert conflict.status_code == 409

    # Map WhatsApp 24-hour window error (131047) cleanly
    wa_adapter = WhatsAppAdapter(get_settings())
    with patch(
        "httpx.Client.post",
        return_value=_mock_httpx_response(
            400,
            {"error": {"code": 131047, "message": "Re-engagement message"}},
        ),
    ):
        win_err = wa_adapter.publish_post_sync(
            access_token="tok",
            account={"platform_account_id": "1536152552906521"},
            snapshot={"caption": "Hi", "recipient_phone": "+15551234567"},
            uploaded_media=[],
        )
        assert win_err.success is False
        assert win_err.error_code == "WHATSAPP_WINDOW_EXPIRED"

    # Webhook delivery status update on publish_jobs with HMAC SHA-256 verification
    db = get_db_manager().get_async_db()
    user_a_oid = to_object_id(user_a["user"]["id"])
    await db[Collections.PUBLISH_JOBS].insert_one(
        {
            "user_id": user_a_oid,
            "platform": "whatsapp",
            "operation_id": "op_wa_1",
            "social_account_id": user_a_oid,
            "idempotency_key": "op_wa_1:acct1",
            "status": PublishJobStatus.PUBLISHED.value,
            "external_post_id": "wamid.HBgMNTU1MDEwMjAyMA==",
            "created_at": utc_now(),
            "updated_at": utc_now(),
        }
    )
    hook_body = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "statuses": [
                                    {"id": "wamid.HBgMNTU1MDEwMjAyMA==", "status": "delivered"}
                                ]
                            }
                        }
                    ]
                }
            ],
        }
    ).encode("utf-8")
    sig = "sha256=" + hmac.new(b"fb_test_secret", hook_body, hashlib.sha256).hexdigest()

    bad_hook = await client.post(
        "/api/v1/webhooks/meta",
        content=hook_body,
        headers={"X-Hub-Signature-256": "sha256=deadbeef", "Content-Type": "application/json"},
    )
    assert bad_hook.status_code == 401

    good_hook = await client.post(
        "/api/v1/webhooks/meta",
        content=hook_body,
        headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"},
    )
    assert good_hook.status_code == 200
    assert good_hook.json()["data"]["statuses_updated"] == 1
    updated_job = await db[Collections.PUBLISH_JOBS].find_one(
        {"external_post_id": "wamid.HBgMNTU1MDEwMjAyMA=="}
    )
    assert updated_job is not None
    assert updated_job["webhook_delivery_status"] == "delivered"


@pytest.mark.asyncio
async def test_x_credits_error_youtube_content_guard_direct_media_upload_and_platform_filter_publish(
    client: AsyncClient,
    verified_user_factory: Any,
) -> None:
    user = await verified_user_factory(email="multi_pub@example.com")
    other = await verified_user_factory(email="multi_other@example.com")
    headers = user["headers"]

    # X payment/credit error mapped accurately & YouTube rejects image/text-only
    x_adapter = XAdapter(get_settings())
    with patch(
        "httpx.Client.post",
        return_value=_mock_httpx_response(
            402, {"title": "CreditsDepleted", "detail": "Insufficient API credits"}
        ),
    ):
        x_out = x_adapter.publish_post_sync(
            access_token="xtok",
            account={"platform_account_id": "x_1", "username": "xuser"},
            snapshot={"caption": "Test tweet"},
            uploaded_media=[],
        )
        assert x_out.success is False
        assert x_out.http_status == 402
        assert x_out.retryable is False

    yt_adapter = YouTubeAdapter(get_settings())
    yt_errs, _ = yt_adapter.validate_post(
        variant={"caption": "Text only"}, media_items=[], account={}
    )
    assert yt_errs

    # Direct multipart upload (mocked R2 put_object_bytes + delete_object)
    with (
        patch("app.services.storage_service.R2StorageService.put_object_bytes", new=AsyncMock()),
        patch("app.services.storage_service.R2StorageService.delete_object", new=AsyncMock()),
        patch(
            "app.services.storage_service.R2StorageService.create_presigned_get_url",
            new=AsyncMock(return_value="https://r2.example.com/thumb.jpg"),
        ),
    ):
        # Corrupted binary spoofed as PNG rejected 422
        bad_up = await client.post(
            "/api/v1/media/upload",
            headers=headers,
            files={"file": ("evil.png", b"#!/bin/sh\nrm -rf /", "image/png")},
            data={"media_type": "image"},
        )
        assert bad_up.status_code == 422

        ok_up = await client.post(
            "/api/v1/media/upload",
            headers=headers,
            files={"file": ("sample.png", _make_png_bytes(40, 40), "image/png")},
            data={"media_type": "image"},
        )
        assert ok_up.status_code == 201, ok_up.text
        media_id = ok_up.json()["data"]["id"]
        assert ok_up.json()["data"]["status"] == "ready"
        assert ok_up.json()["data"]["width"] == 40

        # Cross-user GET / DELETE rejected 404
        assert (await client.get(f"/api/v1/media/{media_id}", headers=other["headers"])).status_code == 404
        assert (
            await client.delete(f"/api/v1/media/{media_id}", headers=other["headers"])
        ).status_code == 404
        assert (await client.get(f"/api/v1/media/{media_id}", headers=headers)).status_code == 200
        assert (await client.delete(f"/api/v1/media/{media_id}", headers=headers)).status_code == 200

    # Multi-platform publish with platforms=["facebook","telegram"] -> Instagram gets SKIPPED,
    # partial failure leaves Facebook PUBLISHED and Telegram FAILED, retry retries ONLY Telegram!
    fb_id = await _seed_connected_account(
        user_id=user["user"]["id"],
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        username="fb_page",
    )
    ig_id = await _seed_connected_account(
        user_id=user["user"]["id"],
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="ig_biz",
    )
    tg_id = await _seed_connected_account(
        user_id=user["user"]["id"],
        platform=SocialPlatform.TELEGRAM,
        account_type=AccountType.TELEGRAM_CHANNEL,
        username="tg_chan",
    )

    post_resp = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "description": "SocialSphere API Integration Test",
            "target_account_ids": [fb_id, ig_id, tg_id],
        },
    )
    assert post_resp.status_code == 201
    post_id = post_resp.json()["data"]["id"]

    fb_pub_mock = MagicMock(
        return_value=PublishOutcome(
            success=True,
            external_post_id="fb_post_100",
            external_post_url="https://www.facebook.com/fb_post_100",
            http_status=200,
        )
    )
    tg_fail_mock = MagicMock(
        return_value=PublishOutcome(
            success=False,
            retryable=False,
            http_status=403,
            error_code="TELEGRAM_PERMISSION_DENIED",
            error_message="Bot lacks post rights",
        )
    )
    with (
        patch.object(FacebookAdapter, "publish_post_sync", new=fb_pub_mock),
        patch.object(TelegramAdapter, "publish_post_sync", new=tg_fail_mock),
    ):
        pub_resp = await client.post(
            f"/api/v1/posts/{post_id}/publish",
            headers=headers,
            json={
                "platforms": ["facebook", "telegram"],
                "publish_now": True,
                "idempotency_key": "multi_idem_12345",
            },
        )
        assert pub_resp.status_code == 202, pub_resp.text
        idem_replay = await client.post(
            f"/api/v1/posts/{post_id}/publish",
            headers=headers,
            json={
                "platforms": ["facebook", "telegram"],
                "publish_now": True,
                "idempotency_key": "multi_idem_12345",
            },
        )
        assert idem_replay.status_code == 202
        assert idem_replay.json()["data"]["operation_id"] == pub_resp.json()["data"]["operation_id"]

    status_resp = await client.get(f"/api/v1/posts/{post_id}/status", headers=headers)
    assert status_resp.status_code == 200
    sdata = status_resp.json()["data"]
    assert sdata["post_status"] == PostStatus.PARTIALLY_PUBLISHED.value
    assert sdata["skipped_jobs"] == 1
    assert sdata["completed_jobs"] == 1
    assert sdata["failed_jobs"] == 1
    by_plat = {j["platform"]: j for j in sdata["jobs"]}
    assert by_plat["instagram"]["status"] == PublishJobStatus.SKIPPED.value
    assert by_plat["facebook"]["status"] == PublishJobStatus.PUBLISHED.value
    assert by_plat["telegram"]["status"] == PublishJobStatus.FAILED.value

    # Retry replays ONLY failed Telegram job, leaving Facebook untouched
    tg_ok_mock = MagicMock(
        return_value=PublishOutcome(
            success=True,
            external_post_id="5544",
            external_post_url="https://t.me/tg_chan/5544",
            http_status=200,
        )
    )
    with (
        patch.object(FacebookAdapter, "publish_post_sync", new=fb_pub_mock),
        patch.object(TelegramAdapter, "publish_post_sync", new=tg_ok_mock),
    ):
        retry_resp = await client.post(f"/api/v1/posts/{post_id}/retry", headers=headers)
        assert retry_resp.status_code == 202, retry_resp.text

    assert fb_pub_mock.call_count == 1
    assert tg_ok_mock.call_count == 1

    final_st = (await client.get(f"/api/v1/posts/{post_id}/status", headers=headers)).json()["data"]
    assert final_st["post_status"] == PostStatus.PUBLISHED.value


@pytest.mark.asyncio
async def test_diagnostics_test_publish_admin_rbac_and_pinterest_503(
    client: AsyncClient,
    verified_user_factory: Any,
) -> None:
    normal = await verified_user_factory(email="diag_normal@example.com")
    admin = await verified_user_factory(email="diag_admin@example.com", role=UserRole.ADMIN)

    # Non-admin blocked 403
    denied = await client.post(
        "/api/v1/integrations/telegram/test-publish",
        headers=normal["headers"],
        json={"dry_run": True},
    )
    assert denied.status_code == 403

    # Admin calling unconfigured Pinterest -> 503 PROVIDER_UNCONFIGURED
    pin_unconf = await client.post(
        "/api/v1/integrations/pinterest/test-publish",
        headers=admin["headers"],
        json={"dry_run": True},
    )
    assert pin_unconf.status_code == 503
    assert pin_unconf.json()["error"]["code"] == "PROVIDER_UNCONFIGURED"

    # Admin dry_run=false without confirm_external_send -> 422 CONFIRMATION_REQUIRED
    no_confirm = await client.post(
        "/api/v1/integrations/telegram/test-publish",
        headers=admin["headers"],
        json={"dry_run": False, "confirm_external_send": False},
    )
    assert no_confirm.status_code == 422
    assert no_confirm.json()["error"]["code"] == "CONFIRMATION_REQUIRED"

    # Admin dry_run=true validates without external call
    dry = await client.post(
        "/api/v1/integrations/telegram/test-publish",
        headers=admin["headers"],
        json={"dry_run": True, "caption": "SocialSphere API Integration Test"},
    )
    assert dry.status_code == 200
    assert dry.json()["data"]["valid"] is True
