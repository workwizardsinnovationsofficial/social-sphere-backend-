from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from app.core.config import (
    Settings,
    detect_duplicate_env_keys,
    get_settings,
    is_placeholder_value,
    validate_redirect_uri,
)
from app.core.database import Collections, get_db_manager
from app.core.exceptions import UnauthorizedException
from app.enums.media import MediaType
from app.enums.social import AccountType, SocialPlatform
from app.integrations.base import OAuthTokenBundle, SocialProfileCandidate
from app.integrations.twitter.adapter import XAdapter
from app.integrations.youtube.adapter import YouTubeAdapter
from app.services.auth_service import AuthService
from app.utils.time import utc_now
from httpx import ASGITransport, AsyncClient
from redis.exceptions import RedisError
from tests.integration.test_posts_ai_and_publishing import _seed_connected_account


@pytest.mark.asyncio
async def test_google_oidc_login_id_token_validation_and_dev_code_exchange(
    client: AsyncClient,
) -> None:
    # Step 1: Request Google Login URL -> includes openid email profile, PKCE, state, nonce
    login_init = await client.get("/api/v1/auth/google/login")
    assert login_init.status_code == 200, login_init.text
    data = login_init.json()["data"]
    auth_url = data["authorization_url"]
    assert "scope=openid+email+profile" in auth_url
    assert "nonce=" in auth_url
    assert "code_challenge=" in auth_url
    assert "prompt=select_account+consent" in auth_url
    state = auth_url.split("state=")[1].split("&")[0]
    nonce = auth_url.split("nonce=")[1].split("&")[0]

    # Mock Google token exchange & cryptographic ID token verification
    mock_token_resp = MagicMock(spec=httpx.Response)
    mock_token_resp.status_code = 200
    mock_token_resp.json.return_value = {
        "access_token": "google_access_tok",
        "id_token": "mock.jwt.id_token",
    }

    with (
        patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_token_resp)),
        patch(
            "google.oauth2.id_token.verify_oauth2_token",
            return_value={
                "iss": "https://accounts.google.com",
                "aud": "google_test_id",
                "sub": "google-sub-999888",
                "email": "oidcuser@example.com",
                "email_verified": True,
                "name": "OIDC Tester",
                "nonce": nonce,
            },
        ),
    ):
        cb = await client.get(f"/api/v1/auth/google/callback?code=g_auth_code&state={state}")
        assert cb.status_code == 200, cb.text
        cb_data = cb.json()["data"]
        assert "access_token" not in cb_data
        assert "refresh_token" not in cb_data
        login_code = cb_data["login_code"]
        assert cb_data["user"]["email"] == "oidcuser@example.com"
        assert cb_data["user"]["is_verified"] is True

    # Reused OAuth state is rejected
    replay_state = await client.get(f"/api/v1/auth/google/callback?code=g_auth_code&state={state}")
    assert replay_state.status_code == 401

    # Exchange single-use login_code in Swagger helper for JWT access token
    exch = await client.post("/api/v1/auth/google/exchange-code", json={"login_code": login_code})
    assert exch.status_code == 200, exch.text
    exch_data = exch.json()["data"]
    assert exch_data["access_token"]
    assert exch_data["refresh_token"]
    assert exch_data["is_verified"] is True
    assert exch_data["show_verification_popup"] is False

    # Replay of login_code fails
    exch_replay = await client.post(
        "/api/v1/auth/google/exchange-code", json={"login_code": login_code}
    )
    assert exch_replay.status_code == 401

    # Exchanged access token works on protected routes, while YouTube connections remain unlinked
    headers = {"Authorization": f"Bearer {exch_data['access_token']}"}
    me = await client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200
    dash = await client.get("/api/v1/dashboard", headers=headers)
    assert dash.status_code == 200
    assert dash.json()["data"]["is_verified"] is True
    assert dash.json()["data"]["show_verification_popup"] is False
    yt_status = await client.get("/api/v1/youtube/status", headers=headers)
    assert yt_status.status_code == 200
    assert yt_status.json()["data"]["connected_channels"] == []


def test_google_id_token_rejects_bad_issuer_and_nonce_mismatch() -> None:
    with patch(
        "google.oauth2.id_token.verify_oauth2_token",
        return_value={
            "iss": "https://evil.example.com",
            "aud": "google_test_id",
            "sub": "123",
            "nonce": "expected_nonce",
        },
    ):
        with pytest.raises(UnauthorizedException):
            AuthService._verify_google_id_token_sync(
                "jwt", client_id="google_test_id", expected_nonce="expected_nonce"
            )

    with patch(
        "google.oauth2.id_token.verify_oauth2_token",
        return_value={
            "iss": "https://accounts.google.com",
            "aud": "google_test_id",
            "sub": "123",
            "nonce": "wrong_nonce",
        },
    ):
        with pytest.raises(UnauthorizedException):
            AuthService._verify_google_id_token_sync(
                "jwt", client_id="google_test_id", expected_nonce="expected_nonce"
            )


def test_google_login_and_youtube_credentials_are_strictly_separate() -> None:
    settings = Settings(
        APP_ENV="test",
        GOOGLE_CLIENT_ID="only_google_id",
        GOOGLE_CLIENT_SECRET="only_google_secret",
        YOUTUBE_CLIENT_ID="only_yt_id",
        YOUTUBE_CLIENT_SECRET="",
    )
    yt = YouTubeAdapter(settings)
    assert yt.is_configured() is False
    assert settings.integration_status["google"] is True
    assert settings.integration_status["youtube"] is False


@pytest.mark.asyncio
async def test_youtube_and_x_authorize_callback_and_pinterest_disabled(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="providers@example.com")
    headers = user["headers"]

    # 1. YouTube authorize & callback (mocked Google OAuth)
    yt_auth = await client.get("/api/v1/connections/youtube/authorize", headers=headers)
    assert yt_auth.status_code == 200, yt_auth.text
    yt_url = yt_auth.json()["data"]["authorization_url"]
    assert "youtube.upload" in yt_url
    assert "youtube.readonly" in yt_url
    yt_state = yt_url.split("state=")[1].split("&")[0]

    yt_bundle = OAuthTokenBundle(
        access_token="yt_secret_access",
        refresh_token="yt_secret_refresh",
        expires_at=utc_now() + timedelta(hours=1),
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    yt_channel = SocialProfileCandidate(
        platform_account_id="UC_customer_channel_1",
        account_type=AccountType.YOUTUBE_CHANNEL,
        username="@customerchannel",
        display_name="Customer Channel",
    )
    with (
        patch(
            "app.integrations.youtube.adapter.YouTubeAdapter.exchange_authorization_code",
            new=AsyncMock(return_value=yt_bundle),
        ),
        patch(
            "app.integrations.youtube.adapter.YouTubeAdapter.fetch_available_accounts",
            new=AsyncMock(return_value=[yt_channel]),
        ),
    ):
        yt_cb = await client.get(
            f"/api/v1/connections/youtube/callback?code=yt_code&state={yt_state}"
        )
        assert yt_cb.status_code == 200, yt_cb.text
        assert "yt_secret_access" not in yt_cb.text
        assert "yt_secret_refresh" not in yt_cb.text
        assert len(yt_cb.json()["data"]["connected_accounts"]) == 1

    yt_status = await client.get("/api/v1/youtube/status", headers=headers)
    assert yt_status.status_code == 200
    assert yt_status.json()["data"]["default_privacy_status"] == "private"
    assert len(yt_status.json()["data"]["connected_channels"]) == 1

    # 2. X OAuth 2.0 PKCE authorize & callback (mocked X API)
    x_auth = await client.get("/api/v1/connections/x/authorize", headers=headers)
    assert x_auth.status_code == 200, x_auth.text
    x_url = x_auth.json()["data"]["authorization_url"]
    assert "code_challenge=" in x_url
    assert "offline.access" in x_url
    x_state = x_url.split("state=")[1].split("&")[0]

    x_bundle = OAuthTokenBundle(
        access_token="x_secret_access",
        refresh_token="x_secret_refresh",
        expires_at=utc_now() + timedelta(hours=2),
        scopes=["tweet.read", "tweet.write", "users.read", "offline.access"],
    )
    x_user = SocialProfileCandidate(
        platform_account_id="x_uid_42",
        account_type=AccountType.X_USER,
        username="customer_x",
        display_name="Customer X",
    )
    with (
        patch(
            "app.integrations.twitter.adapter.XAdapter.exchange_authorization_code",
            new=AsyncMock(return_value=x_bundle),
        ),
        patch(
            "app.integrations.twitter.adapter.XAdapter.fetch_available_accounts",
            new=AsyncMock(return_value=[x_user]),
        ),
    ):
        x_cb = await client.get(f"/api/v1/connections/x/callback?code=x_code&state={x_state}")
        assert x_cb.status_code == 200, x_cb.text
        assert "x_secret_access" not in x_cb.text
        assert len(x_cb.json()["data"]["connected_accounts"]) == 1

    # 3. Pinterest pending/disabled returns 503 PROVIDER_UNCONFIGURED safely
    pin_status = await client.get("/api/v1/pinterest/status", headers=headers)
    assert pin_status.status_code == 200
    assert pin_status.json()["data"]["configured"] is False
    assert pin_status.json()["data"]["availability_status"] == "trial_access_pending"

    pin_auth = await client.get("/api/v1/connections/pinterest/authorize", headers=headers)
    assert pin_auth.status_code == 503
    assert pin_auth.json()["error"]["code"] == "PROVIDER_UNCONFIGURED"

    pin_boards = await client.get(
        "/api/v1/pinterest/boards?account_id=65f000000000000000000001", headers=headers
    )
    assert pin_boards.status_code == 503

    # 4. Provider status summary reports all integrations cleanly
    summary = await client.get("/api/v1/connections/status-summary", headers=headers)
    assert summary.status_code == 200
    assert summary.json()["data"]["telegram"]["status"] == "configured"
    assert summary.json()["data"]["pinterest"]["status"] == "trial_access_pending"


def test_x_adapter_error_classification_and_youtube_private_default() -> None:
    x = XAdapter()
    mock_402 = MagicMock(spec=httpx.Response)
    mock_402.status_code = 402
    mock_402.text = "Credits depleted for X API tier"
    with patch("httpx.Client.post", return_value=mock_402):
        out_402 = x.publish_post_sync(
            access_token="tok",
            account={"username": "u"},
            snapshot={"caption": "hello"},
            uploaded_media=[],
        )
    assert out_402.success is False
    assert out_402.retryable is False
    assert out_402.error_code == "X_BILLING_OR_CREDITS_REQUIRED"

    mock_403 = MagicMock(spec=httpx.Response)
    mock_403.status_code = 403
    mock_403.text = "OAuth2 scope tweet.write missing"
    with patch("httpx.Client.post", return_value=mock_403):
        out_403 = x.publish_post_sync(
            access_token="tok",
            account={"username": "u"},
            snapshot={"caption": "hello"},
            uploaded_media=[],
        )
    assert out_403.error_code == "X_INSUFFICIENT_PERMISSIONS"

    # Verify YouTube defaults privacyStatus to private when omitted/invalid
    yt = YouTubeAdapter()
    captured_json: dict[str, Any] = {}
    mock_init = MagicMock(spec=httpx.Response)
    mock_init.status_code = 200
    mock_init.headers = {"Location": "https://upload.youtube.test/session1"}
    mock_dl = MagicMock(spec=httpx.Response)
    mock_dl.status_code = 200
    mock_dl.content = b"video-bytes"
    mock_up = MagicMock(spec=httpx.Response)
    mock_up.status_code = 200
    mock_up.json.return_value = {"id": "yt_vid_123"}

    def _cap_post(self: Any, url: str, **kwargs: Any) -> MagicMock:
        captured_json.update(kwargs.get("json", {}))
        return mock_init

    with (
        patch("httpx.Client.post", new=_cap_post),
        patch("httpx.Client.get", return_value=mock_dl),
        patch("httpx.Client.put", return_value=mock_up),
    ):
        res = yt.publish_post_sync(
            access_token="tok",
            account={"platform_account_id": "ch1", "username": "ch1"},
            snapshot={"title": "Test Video", "caption": "Desc", "privacy_status": ""},
            uploaded_media=[
                {
                    "media_type": MediaType.VIDEO,
                    "mime_type": "video/mp4",
                    "download_url": "https://r2.test/v.mp4",
                }
            ],
        )
    assert res.success is True
    assert captured_json["status"]["privacyStatus"] == "private"


@pytest.mark.asyncio
async def test_jobs_endpoint_and_swagger_ui_security_schema(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user_a = await verified_user_factory(email="joba@example.com")
    user_b = await verified_user_factory(email="jobb@example.com")

    acct_a = await _seed_connected_account(
        user_id=user_a["user"]["id"],
        platform=SocialPlatform.X,
        account_type=AccountType.X_USER,
        username="job_x_a",
    )
    post = (
        await client.post(
            "/api/v1/posts",
            headers=user_a["headers"],
            json={"description": "Job status check", "target_account_ids": [acct_a]},
        )
    ).json()["data"]

    with patch(
        "app.integrations.twitter.adapter.XAdapter.publish_post_sync",
        return_value=MagicMock(
            success=True,
            external_post_id="tw_1",
            external_post_url="https://x.com/job_x_a/status/tw_1",
            http_status=201,
            provider_request_id="req1",
            ambiguous=False,
            retryable=False,
            retry_after_seconds=None,
            error_code=None,
            error_message=None,
            manual_share_data=None,
        ),
    ):
        pub = await client.post(
            f"/api/v1/posts/{post['id']}/publish",
            headers=user_a["headers"],
            json={"confirm_publish": True, "expected_version": 1},
        )
        assert pub.status_code == 202
        job_id = pub.json()["data"]["jobs"][0]["id"]

    # Owner can view job via GET /api/v1/jobs/{job_id}
    job_resp = await client.get(f"/api/v1/jobs/{job_id}", headers=user_a["headers"])
    assert job_resp.status_code == 200
    assert job_resp.json()["data"]["id"] == job_id

    # Cross-user access returns 404
    cross_resp = await client.get(f"/api/v1/jobs/{job_id}", headers=user_b["headers"])
    assert cross_resp.status_code == 404

    # Health alias and Swagger UI / OpenAPI security schema in dev/test
    assert (await client.get("/health")).status_code == 200
    docs = await client.get("/docs")
    assert docs.status_code == 200
    openapi = (await client.get("/openapi.json")).json()
    assert "HTTPBearer" in openapi["components"]["securitySchemes"]
    tag_names = {t["name"] for t in openapi["tags"]}
    for expected in (
        "Health",
        "Authentication",
        "Users",
        "Google Login",
        "Social Connections",
        "YouTube",
        "X",
        "Pinterest",
        "Media",
        "Posts",
        "Publishing",
        "Jobs",
        "Settings",
    ):
        assert expected in tag_names
    get_settings.cache_clear()


def test_google_oauth_config_validation_and_duplicate_env_detection(tmp_path: Path) -> None:
    assert is_placeholder_value("") is True
    assert is_placeholder_value("YOUR_ACTUAL_NEW_SECRET") is True
    assert is_placeholder_value("GOCSPX-realSampleValue123") is False

    # Corrupted redirect URI containing pasted placeholder is rejected
    bad_settings = Settings(
        _env_file=None,
        APP_ENV="test",
        GOOGLE_CLIENT_ID="900033138776-example.apps.googleusercontent.com",
        GOOGLE_CLIENT_SECRET="valid-secret-value",
        GOOGLE_REDIRECT_URI="http://l_ACTUAL_CLIENT_SECRocalhost:8000/api/v1/auth/google/callback",
    )
    ok, issue = bad_settings.validate_google_oauth_config()
    assert ok is False
    assert issue is not None
    assert bad_settings.integration_status["google"] is False

    # Placeholder secret is rejected cleanly
    placeholder_settings = Settings(
        _env_file=None,
        APP_ENV="test",
        GOOGLE_CLIENT_ID="900033138776-example.apps.googleusercontent.com",
        GOOGLE_CLIENT_SECRET="YOUR_ACTUAL_NEW_SECRET",
        GOOGLE_REDIRECT_URI="http://localhost:8000/api/v1/auth/google/callback",
    )
    assert placeholder_settings.validate_google_oauth_config()[0] is False

    # Production requires HTTPS redirect URI
    with pytest.raises(ValueError):
        validate_redirect_uri(
            "http://localhost:8000/api/v1/auth/google/callback",
            field_name="GOOGLE_REDIRECT_URI",
            is_production=True,
        )

    # Valid Google config passes
    valid_settings = Settings(
        _env_file=None,
        APP_ENV="test",
        GOOGLE_CLIENT_ID="900033138776-example.apps.googleusercontent.com",
        GOOGLE_CLIENT_SECRET="valid-secret-value",
        GOOGLE_REDIRECT_URI="http://localhost:8000/api/v1/auth/google/callback",
    )
    assert valid_settings.validate_google_oauth_config() == (True, None)

    # Duplicate .env key detector reports only key names, never values
    env_file = tmp_path / ".env"
    env_file.write_text(
        "GOOGLE_CLIENT_ID=a\n# comment\nGOOGLE_REDIRECT_URI=x\nGOOGLE_CLIENT_ID=b\n",
        encoding="utf-8",
    )
    assert detect_duplicate_env_keys(env_file) == ["GOOGLE_CLIENT_ID"]


@pytest.mark.asyncio
async def test_google_unconfigured_or_corrupted_redirect_returns_503(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "GOOGLE_REDIRECT_URI",
        "http://l_ACTUAL_CLIENT_SECRocalhost:8000/api/v1/auth/google/callback",
    )
    get_settings.cache_clear()
    try:
        resp = await client.get("/api/v1/auth/google/login?redirect=false")
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "PROVIDER_UNCONFIGURED"
        assert "invalid redirect uri" in resp.json()["error"]["message"].lower()
    finally:
        monkeypatch.delenv("GOOGLE_REDIRECT_URI", raising=False)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_google_oauth_redirect_and_browser_session_binding(test_app: Any) -> None:
    # Use localhost base_url matching GOOGLE_REDIRECT_URI host to test browser cookie binding
    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://localhost:8000",
    ) as local_client:
        # Test A: redirect=false returns decoded exact redirect_uri
        init_json = await local_client.get("/api/v1/auth/google/login?redirect=false")
        assert init_json.status_code == 200
        auth_url = init_json.json()["data"]["authorization_url"]
        qs = parse_qs(urlparse(auth_url).query)
        assert qs["redirect_uri"] == ["http://localhost:8000/api/v1/auth/google/callback"]
        assert qs["code_challenge_method"] == ["S256"]
        assert qs["scope"] == ["openid email profile"]

        # Test B: redirect=true sets HttpOnly browser state binding cookie
        redir = await local_client.get(
            "/api/v1/auth/google/login?redirect=true", follow_redirects=False
        )
        assert redir.status_code == 302
        location = redir.headers["location"]
        assert location.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
        assert "sh_oauth_bind" in redir.cookies

        redir_qs = parse_qs(urlparse(location).query)
        bound_state = redir_qs["state"][0]
        assert redir_qs["nonce"][0]

        # Forged callback from a different browser without sh_oauth_bind fails even with valid state
        async with AsyncClient(
            transport=ASGITransport(app=test_app),
            base_url="http://localhost:8000",
        ) as attacker_client:
            forged = await attacker_client.get(
                f"/api/v1/auth/google/callback?code=g_code&state={bound_state}"
            )
            assert forged.status_code == 401
            assert forged.json()["error"]["code"] == "OAUTH_STATE_INVALID"

        # Valid browser session (re-initiated cleanly with matching cookie) succeeds
        redir2 = await local_client.get(
            "/api/v1/auth/google/login?redirect=true", follow_redirects=False
        )
        assert redir2.status_code == 302
        redir2_qs = parse_qs(urlparse(redir2.headers["location"]).query)
        state2 = redir2_qs["state"][0]
        nonce2 = redir2_qs["nonce"][0]

        mock_token_resp = MagicMock(spec=httpx.Response)
        mock_token_resp.status_code = 200
        mock_token_resp.json.return_value = {
            "access_token": "g_acc",
            "id_token": "mock.jwt",
        }
        with (
            patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_token_resp)),
            patch(
                "google.oauth2.id_token.verify_oauth2_token",
                return_value={
                    "iss": "https://accounts.google.com",
                    "aud": "google_test_id",
                    "sub": "google-bound-user-1",
                    "email": "bound@example.com",
                    "email_verified": True,
                    "name": "Bound User",
                    "nonce": nonce2,
                },
            ),
        ):
            cb = await local_client.get(
                f"/api/v1/auth/google/callback?code=g_code&state={state2}"
            )
            assert cb.status_code == 200, cb.text
            assert cb.json()["data"]["login_code"]


@pytest.mark.asyncio
async def test_google_returning_login_updates_last_login_and_prevents_account_takeover(
    client: AsyncClient,
) -> None:
    # 1. First Google sign-in creates user + identity without storing Google tokens
    init1 = await client.get("/api/v1/auth/google/login?redirect=false")
    url1 = init1.json()["data"]["authorization_url"]
    qs1 = parse_qs(urlparse(url1).query)
    mock_tok = MagicMock(spec=httpx.Response)
    mock_tok.status_code = 200
    mock_tok.json.return_value = {
        "access_token": "sensitive_google_access_token",
        "refresh_token": "sensitive_google_refresh_token",
        "id_token": "mock.id.tok",
    }

    with (
        patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_tok)),
        patch(
            "google.oauth2.id_token.verify_oauth2_token",
            return_value={
                "iss": "https://accounts.google.com",
                "aud": "google_test_id",
                "sub": "google-sub-returning-1",
                "email": "returning@example.com",
                "email_verified": True,
                "name": "Returning Google",
                "nonce": qs1["nonce"][0],
            },
        ),
    ):
        cb1 = await client.get(f"/api/v1/auth/google/callback?code=c1&state={qs1['state'][0]}")
        assert cb1.status_code == 200
        assert "sensitive_google_access_token" not in cb1.text
        assert "sensitive_google_refresh_token" not in cb1.text

    db = get_db_manager().get_async_db()
    user_doc1 = await db[Collections.USERS].find_one({"email_normalized": "returning@example.com"})
    identity_doc = await db[Collections.AUTH_IDENTITIES].find_one(
        {"provider": "google", "provider_user_id": "google-sub-returning-1"}
    )
    assert user_doc1 is not None and identity_doc is not None
    assert "access_token" not in identity_doc
    assert "refresh_token" not in identity_doc
    first_login_at = user_doc1["last_login_at"]

    # 2. Second Google sign-in updates last_login_at
    init2 = await client.get("/api/v1/auth/google/login?redirect=false")
    url2 = init2.json()["data"]["authorization_url"]
    qs2 = parse_qs(urlparse(url2).query)
    with (
        patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_tok)),
        patch(
            "google.oauth2.id_token.verify_oauth2_token",
            return_value={
                "iss": "https://accounts.google.com",
                "aud": "google_test_id",
                "sub": "google-sub-returning-1",
                "email": "returning@example.com",
                "email_verified": True,
                "name": "Returning Google",
                "nonce": qs2["nonce"][0],
            },
        ),
    ):
        cb2 = await client.get(f"/api/v1/auth/google/callback?code=c2&state={qs2['state'][0]}")
        assert cb2.status_code == 200

    user_doc2 = await db[Collections.USERS].find_one({"_id": user_doc1["_id"]})
    assert user_doc2 is not None
    assert user_doc2["last_login_at"] >= first_login_at

    # 3. Pre-existing local email user cannot be hijacked via a new Google sub
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Local User",
            "email": "localowner@example.com",
            "password": "StrongPassword!123",
        },
    )
    assert reg.status_code == 201
    init3 = await client.get("/api/v1/auth/google/login?redirect=false")
    qs3 = parse_qs(urlparse(init3.json()["data"]["authorization_url"]).query)
    with (
        patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_tok)),
        patch(
            "google.oauth2.id_token.verify_oauth2_token",
            return_value={
                "iss": "https://accounts.google.com",
                "aud": "google_test_id",
                "sub": "new-google-sub-hijack-attempt",
                "email": "localowner@example.com",
                "email_verified": True,
                "name": "Hijack Attempt",
                "nonce": qs3["nonce"][0],
            },
        ),
    ):
        cb3 = await client.get(f"/api/v1/auth/google/callback?code=c3&state={qs3['state'][0]}")
        assert cb3.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_status", "provider_err", "provider_desc", "expected_status", "expected_fragment"),
    [
        (401, "invalid_client", "Unauthorized", 502, "invalid_client"),
        (400, "redirect_uri_mismatch", "Mismatch", 400, "redirect_uri_mismatch"),
        (400, "invalid_grant", "Malformed auth code.", 401, "invalid_grant"),
        (400, "invalid_grant", "Invalid code verifier.", 401, "pkce"),
        (400, "invalid_request", "Missing parameter", 400, "invalid_request"),
    ],
)
async def test_google_oauth_provider_errors_are_sanitized(
    client: AsyncClient,
    provider_status: int,
    provider_err: str,
    provider_desc: str,
    expected_status: int,
    expected_fragment: str,
) -> None:
    init_resp = await client.get("/api/v1/auth/google/login?redirect=false")
    state = parse_qs(urlparse(init_resp.json()["data"]["authorization_url"]).query)["state"][0]

    err_resp = MagicMock(spec=httpx.Response)
    err_resp.status_code = provider_status
    err_resp.json.return_value = {"error": provider_err, "error_description": provider_desc}

    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=err_resp)):
        cb = await client.get(f"/api/v1/auth/google/callback?code=bad_code&state={state}")

    assert cb.status_code == expected_status
    body = cb.json()
    assert expected_fragment in body["error"]["message"].lower()
    assert "google_test_secret" not in cb.text


@pytest.mark.asyncio
async def test_google_access_denied_redis_failure_and_jwt_protection(client: AsyncClient) -> None:
    # access_denied callback query param
    denied = await client.get("/api/v1/auth/google/callback?error=access_denied&state=any_state")
    assert denied.status_code == 401
    assert denied.json()["error"]["details"]["provider_error"] == "access_denied"

    # Redis failure returns sanitized 503 without exposing Redis URL
    mock_pipe = MagicMock()
    mock_pipe.execute = AsyncMock(side_effect=RedisError("redis://127.0.0.1:6379 refused"))
    mock_redis = MagicMock()
    mock_redis.pipeline.return_value = mock_pipe
    mock_redis.set = AsyncMock(side_effect=RedisError("redis://127.0.0.1:6379 refused"))
    with patch("app.core.redis.RedisManager.get_async_client", return_value=mock_redis):
        redis_down = await client.get("/api/v1/auth/google/login?redirect=false")
    assert redis_down.status_code == 503
    assert "6379" not in redis_down.text

    # Also test Redis failure specifically inside AuthService state store (when rate limit succeeds)
    with (
        patch("app.core.redis.RedisManager.check_rate_limit", new=AsyncMock(return_value=(True, 19, 0))),
        patch("app.core.redis.RedisManager.get_async_client", return_value=mock_redis),
    ):
        state_store_down = await client.get("/api/v1/auth/google/login?redirect=false")
    assert state_store_down.status_code == 503
    assert "6379" not in state_store_down.text

    # Unauthenticated / invalid / expired JWT protection on /auth/me
    assert (await client.get("/api/v1/auth/me")).status_code == 401
    assert (
        await client.get("/api/v1/auth/me", headers={"Authorization": "Bearer invalid.jwt.value"})
    ).status_code == 401

    settings = get_settings()
    expired_payload = {
        "sub": "65f000000000000000000001",
        "sid": "65f000000000000000000002",
        "role": "user",
        "type": "access",
        "iss": settings.JWT_ISSUER,
        "aud": settings.JWT_AUDIENCE,
        "iat": int((utc_now() - timedelta(hours=2)).timestamp()),
        "exp": int((utc_now() - timedelta(hours=1)).timestamp()),
    }
    expired_jwt = jwt.encode(expired_payload, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)
    expired_resp = await client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {expired_jwt}"}
    )
    assert expired_resp.status_code == 401
