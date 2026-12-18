from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from app.core.database import Collections, get_db_manager
from app.core.security import hash_token
from app.utils.time import utc_now
from bson import ObjectId
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_manual_registration_and_verification_workflow(client: AsyncClient) -> None:
    # Step 1-6: Register user -> is_authenticated=True, is_verified=False, show_verification_popup=True
    with patch("app.services.email_service.EmailService.enqueue_email") as mock_enqueue:
        reg_resp = await client.post(
            "/api/v1/auth/register",
            json={
                "name": "Bob Builder",
                "email": "Bob@Example.com",
                "password": "StrongPassword123!",
            },
        )
        assert reg_resp.status_code == 201, reg_resp.text
        body = reg_resp.json()
        assert body["success"] is True
        data = body["data"]
        assert data["is_authenticated"] is True
        assert data["is_verified"] is False
        assert data["verification_required"] is True
        assert data["show_verification_popup"] is True
        assert data["user"]["email"] == "bob@example.com"
        assert "password_hash" not in data["user"]
        # Registration MUST NOT auto-send verification email
        mock_enqueue.assert_not_called()

    # Duplicate registration (with mixed case and surrounding spaces) fails with exact 409 message
    dup_resp = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Bob Duplicate",
            "email": "  BOB@example.com  ",
            "password": "StrongPassword123!",
        },
    )
    assert dup_resp.status_code == 409
    assert dup_resp.json()["error"]["code"] == "CONFLICT"
    assert dup_resp.json()["error"]["message"] == "This email is already registered. Please log in instead."

    headers = {"Authorization": f"Bearer {data['access_token']}"}

    # Step 8-11: Explicit send verification request captures token from email URL
    captured_tokens: list[str] = []
    captured_html: list[str] = []
    captured_subjects: list[str] = []

    def _capture_email(*, to_email: str, subject: str, html_body: str, text_body: str) -> str:
        token = text_body.split("token=")[1].splitlines()[0].strip()
        captured_tokens.append(token)
        captured_html.append(html_body)
        captured_subjects.append(subject)
        return "mock-task-id"

    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_capture_email):
        send_resp = await client.post("/api/v1/auth/send-verification", headers=headers)
        assert send_resp.status_code == 200, send_resp.text
        assert (
            send_resp.json()["message"]
            == "Verification email sent successfully. Please check your inbox."
        )
        assert send_resp.json()["data"]["sent"] is True
        assert len(captured_tokens) == 1
        assert captured_subjects[0].startswith("Verify your email address — ")
        assert "Welcome to " in captured_html[0]
        assert f"/verify-email?token={captured_tokens[0]}" in captured_html[0]
        assert ">Verify Email Address</a>" in captured_html[0]

        # Resend cooldown blocks immediate duplicate send
        cooldown_resp = await client.post("/api/v1/auth/send-verification", headers=headers)
        assert cooldown_resp.status_code == 429

    # Step 13-16: Verify email atomically
    verify_resp = await client.post(
        "/api/v1/auth/verify-email",
        json={"token": captured_tokens[0]},
    )
    assert verify_resp.status_code == 200, verify_resp.text
    assert verify_resp.json()["message"] == "Email verified successfully!"
    assert verify_resp.json()["data"]["is_verified"] is True
    assert verify_resp.json()["data"]["show_verification_popup"] is False
    assert verify_resp.json()["data"]["verification_required"] is False
    assert verify_resp.json()["data"]["user"]["verified_at"] is not None

    # Authenticated endpoints immediately reflect verified state without popup
    sess_after = await client.get("/api/v1/auth/session", headers=headers)
    assert sess_after.status_code == 200
    assert sess_after.json()["data"]["is_verified"] is True
    assert sess_after.json()["data"]["show_verification_popup"] is False

    dash_after = await client.get("/api/v1/dashboard", headers=headers)
    assert dash_after.status_code == 200
    assert dash_after.json()["data"]["is_verified"] is True
    assert dash_after.json()["data"]["show_verification_popup"] is False

    # Replay of same verification token is rejected with resend option
    replay_resp = await client.post(
        "/api/v1/auth/verify-email",
        json={"token": captured_tokens[0]},
    )
    assert replay_resp.status_code == 401
    assert replay_resp.json()["error"]["details"]["can_resend"] is True


@pytest.mark.asyncio
async def test_expired_verification_token_rejected(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user_ctx = await verified_user_factory(email="unver@example.com", verified=False)
    db = get_db_manager().get_async_db()
    raw_token = "expired_token_value_1234567890abcdef"
    await db[Collections.EMAIL_VERIFICATIONS].insert_one(
        {
            "user_id": ObjectId(user_ctx["user"]["id"]),
            "email_normalized": "unver@example.com",
            "token_hash": hash_token(raw_token),
            "expires_at": utc_now() - timedelta(minutes=5),
            "consumed_at": None,
            "created_at": utc_now() - timedelta(minutes=65),
            "updated_at": utc_now(),
        }
    )

    resp = await client.post("/api/v1/auth/verify-email", json={"token": raw_token})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "TOKEN_EXPIRED"


@pytest.mark.asyncio
async def test_login_logout_refresh_rotation_and_reuse_detection(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    await verified_user_factory(email="rot@example.com", password="LoginPass123!")

    # Wrong password returns generic 401
    bad_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "rot@example.com", "password": "WrongPassword!"},
    )
    assert bad_login.status_code == 401
    assert bad_login.json()["error"]["code"] == "INVALID_CREDENTIALS"

    # Correct login
    good_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "rot@example.com", "password": "LoginPass123!"},
    )
    assert good_login.status_code == 200
    d1 = good_login.json()["data"]
    r1 = d1["refresh_token"]
    a1 = d1["access_token"]

    # Rotate refresh token r1 -> r2
    ref1 = await client.post("/api/v1/auth/refresh", json={"refresh_token": r1})
    assert ref1.status_code == 200
    r2 = ref1.json()["data"]["refresh_token"]
    a2 = ref1.json()["data"]["access_token"]
    assert r2 != r1

    # Replay r1 after rotation -> TOKEN_REUSE_DETECTED and entire session family revoked!
    reuse_resp = await client.post("/api/v1/auth/refresh", json={"refresh_token": r1})
    assert reuse_resp.status_code == 401
    assert reuse_resp.json()["error"]["code"] == "TOKEN_REUSE_DETECTED"

    # r2 and a2 are now revoked because the family was compromised
    ref2 = await client.post("/api/v1/auth/refresh", json={"refresh_token": r2})
    assert ref2.status_code == 401
    me_revoked = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {a2}"})
    assert me_revoked.status_code == 401
    assert a1 != ""


@pytest.mark.asyncio
async def test_logout_revokes_session_and_password_reset_revokes_all(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    await verified_user_factory(email="reset@example.com", password="OldPassword123!")

    login1 = await client.post(
        "/api/v1/auth/login",
        json={"email": "reset@example.com", "password": "OldPassword123!"},
    )
    tok1 = login1.json()["data"]["access_token"]
    login2 = await client.post(
        "/api/v1/auth/login",
        json={"email": "reset@example.com", "password": "OldPassword123!"},
    )
    tok2 = login2.json()["data"]["access_token"]

    # Logout session 1
    out = await client.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {tok1}"})
    assert out.status_code == 200
    assert (
        await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tok1}"})
    ).status_code == 401
    # Session 2 still works
    assert (
        await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tok2}"})
    ).status_code == 200

    # Forgot password OTP flow (also returns 200 anti-enumeration response for unknown email)
    import re

    captured_otps: list[str] = []

    def _cap(*, to_email: str, subject: str, html_body: str, text_body: str) -> str:
        match = re.search(r"\b(\d{6})\b", text_body)
        if match:
            captured_otps.append(match.group(1))
        return "task-1"

    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_cap):
        unknown_fp = await client.post(
            "/api/v1/auth/forgot-password", json={"email": "nobody@example.com"}
        )
        assert unknown_fp.status_code == 200
        fp_resp = await client.post(
            "/api/v1/auth/forgot-password", json={"email": "reset@example.com"}
        )
        assert fp_resp.status_code == 200
        assert len(captured_otps) == 1
        challenge_id = fp_resp.json()["data"]["challenge_id"]

    verify_otp_resp = await client.post(
        "/api/v1/auth/forgot-password/verify-otp",
        json={"challenge_id": challenge_id, "otp": captured_otps[0]},
    )
    assert verify_otp_resp.status_code == 200
    reset_token = verify_otp_resp.json()["data"]["reset_token"]

    # Reset password -> revokes session 2 too!
    with patch("app.services.email_service.EmailService.enqueue_email", return_value="task-2"):
        reset_resp = await client.post(
            "/api/v1/auth/reset-password",
            json={
                "token": reset_token,
                "new_password": "BrandNewPassword123!",
                "confirm_password": "BrandNewPassword123!",
            },
        )
    assert reset_resp.status_code == 200
    assert (
        await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {tok2}"})
    ).status_code == 401

    # Old password rejected, new password accepted
    old_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "reset@example.com", "password": "OldPassword123!"},
    )
    assert old_login.status_code == 401

    new_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "reset@example.com", "password": "BrandNewPassword123!"},
    )
    assert new_login.status_code == 200


@pytest.mark.asyncio
async def test_social_login_oauth_state_and_no_silent_email_merge(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    # Existing verified local user with matching email
    await verified_user_factory(email="same@example.com", verified=True)

    with patch.dict("os.environ", {"GOOGLE_CLIENT_ID": "g_id", "GOOGLE_CLIENT_SECRET": "g_sec"}):
        from app.core.config import get_settings

        get_settings.cache_clear()
        start_resp = await client.get("/api/v1/auth/oauth/google")
        assert start_resp.status_code == 200
        auth_url = start_resp.json()["data"]["authorization_url"]
        state = auth_url.split("state=")[1].split("&")[0]

        with patch(
            "app.services.auth_service.AuthService._exchange_and_fetch_login_profile",
            return_value={
                "provider_user_id": "google-sub-123",
                "email": "same@example.com",
                "email_verified": True,
                "name": "Google User",
                "avatar_url": None,
            },
        ):
            # Must NOT silently merge into existing email account!
            cb_conflict = await client.get(
                f"/api/v1/auth/oauth/google/callback?code=authcode&state={state}"
            )
            assert cb_conflict.status_code == 409

        # Replay of consumed OAuth state is rejected
        cb_replay = await client.get(
            f"/api/v1/auth/oauth/google/callback?code=authcode&state={state}"
        )
        assert cb_replay.status_code == 401
        assert cb_replay.json()["error"]["code"] == "OAUTH_STATE_INVALID"
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_manual_signup_blocks_google_oauth_email_and_db_unique_constraint(
    client: AsyncClient,
) -> None:
    db = get_db_manager().get_async_db()

    # Verify unique indexes exist on both email and email_normalized
    indexes = await db[Collections.USERS].index_information()
    assert indexes["uniq_email"]["unique"] is True
    assert indexes["uniq_email_normalized"]["unique"] is True

    # Simulate an existing account created via Google OAuth
    with patch.dict("os.environ", {"GOOGLE_CLIENT_ID": "g_id", "GOOGLE_CLIENT_SECRET": "g_sec"}):
        from app.core.config import get_settings

        get_settings.cache_clear()
        start_resp = await client.get("/api/v1/auth/oauth/google")
        assert start_resp.status_code == 200
        state = start_resp.json()["data"]["authorization_url"].split("state=")[1].split("&")[0]

        with patch(
            "app.services.auth_service.AuthService._exchange_and_fetch_login_profile",
            return_value={
                "provider_user_id": "google-sub-existing-1",
                "email": "GoogleFirst@Example.com",
                "email_verified": True,
                "name": "Google First",
                "avatar_url": None,
            },
        ):
            cb_ok = await client.get(f"/api/v1/auth/oauth/google/callback?code=ok&state={state}")
            assert cb_ok.status_code == 200
        get_settings.cache_clear()

    # Manual signup with the same email (different case & surrounding spaces) must return 409
    dup_manual = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Manual Duplicate",
            "email": "  googlefirst@example.com  ",
            "password": "StrongPassword123!",
        },
    )
    assert dup_manual.status_code == 409
    assert (
        dup_manual.json()["error"]["message"]
        == "This email is already registered. Please log in instead."
    )
    assert await db[Collections.USERS].count_documents({"email_normalized": "googlefirst@example.com"}) == 1

    # Unique DB constraint catches race condition DuplicateKeyError with 409 too
    from pymongo.errors import DuplicateKeyError

    with patch(
        "app.repositories.user_repository.UserRepository.insert_one",
        side_effect=DuplicateKeyError("E11000 duplicate key error collection: socialhub.users index: uniq_email"),
    ):
        race_resp = await client.post(
            "/api/v1/auth/register",
            json={
                "name": "Race User",
                "email": "race@example.com",
                "password": "StrongPassword123!",
            },
        )
    assert race_resp.status_code == 409
    assert (
        race_resp.json()["error"]["message"]
        == "This email is already registered. Please log in instead."
    )


@pytest.mark.asyncio
async def test_email_verification_cancel_unlock_failure_and_frontend_url_rules(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import Settings, get_settings
    from app.services.email_service import EmailService
    from cryptography.fernet import Fernet

    # 1. Manual signup starts unverified and manual login keeps show_verification_popup=True
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Cancel Flow User",
            "email": "cancelflow@example.com",
            "password": "StrongPassword123!",
        },
    )
    assert reg.status_code == 201
    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "cancelflow@example.com", "password": "StrongPassword123!"},
    )
    assert login.status_code == 200
    login_data = login.json()["data"]
    assert login_data["is_verified"] is False
    assert login_data["show_verification_popup"] is True
    headers = {"Authorization": f"Bearer {login_data['access_token']}"}

    # 2. User clicks Cancel: stays logged in, can view dashboard, status remains unverified
    dash = await client.get("/api/v1/dashboard", headers=headers)
    assert dash.status_code == 200
    assert dash.json()["data"]["is_verified"] is False
    assert dash.json()["data"]["show_verification_popup"] is True

    # 3. Restricted actions fail with 403 Forbidden + EMAIL_NOT_VERIFIED + show_verification_popup
    restricted = [
        ("POST", "/api/v1/posts", {"description": "Blocked draft"}),
        ("POST", "/api/v1/posts/65f000000000000000000001/publish", {"confirm_publish": True, "expected_version": 1}),
        ("POST", "/api/v1/posts/65f000000000000000000001/schedule", {"scheduled_at": "2030-01-01T12:00:00Z", "timezone": "UTC", "confirm_schedule": True, "expected_version": 1}),
        ("GET", "/api/v1/connections/youtube/authorize", None),
        ("GET", "/api/v1/connections/x/authorize", None),
    ]
    for method, path, body in restricted:
        r = await client.request(method, path, headers=headers, json=body)
        assert r.status_code == 403, f"Expected 403 on {method} {path}, got {r.status_code}"
        assert r.json()["error"]["code"] == "EMAIL_NOT_VERIFIED"
        assert r.json()["error"]["show_verification_popup"] is True

    # 4. Delivery failure (enqueue returns None) returns 502 and does NOT trap user in cooldown
    with patch("app.services.email_service.EmailService.enqueue_email", return_value=None):
        fail_send = await client.post("/api/v1/auth/send-verification", headers=headers)
    assert fail_send.status_code == 502

    # Unconfigured SMTP provider returns 503 instead of fake success
    monkeypatch.setenv("SMTP_PASSWORD", "")
    get_settings.cache_clear()
    try:
        unconf = await client.post("/api/v1/auth/send-verification", headers=headers)
        assert unconf.status_code == 503
        assert unconf.json()["error"]["code"] == "PROVIDER_UNCONFIGURED"
    finally:
        monkeypatch.setenv("SMTP_PASSWORD", "test_app_password_value")
        get_settings.cache_clear()

    # 5. Configured FRONTEND_URL is used in email CTA button and works immediately after delivery failure
    monkeypatch.setenv("FRONTEND_URL", "https://app.socialsphere.test")
    get_settings.cache_clear()
    captured: dict[str, str] = {}

    def _cap_custom(*, to_email: str, subject: str, html_body: str, text_body: str) -> str:
        captured["html"] = html_body
        captured["token"] = text_body.split("token=")[1].splitlines()[0].strip()
        return "retry-task-1"

    try:
        with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_cap_custom):
            ok_send = await client.post("/api/v1/auth/send-verification", headers=headers)
        assert ok_send.status_code == 200, ok_send.text
        assert f"https://app.socialsphere.test/verify-email?token={captured['token']}" in captured["html"]
        assert ">Verify Email Address</a>" in captured["html"]
    finally:
        monkeypatch.delenv("FRONTEND_URL", raising=False)
        get_settings.cache_clear()

    # Production settings validate FRONTEND_URL cannot point to localhost
    prod_bad = Settings(
        _env_file=None,
        APP_ENV="production",
        JWT_SECRET="prod_secret_key_with_more_than_32_characters",
        TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(),
        COOKIE_SECURE=True,
        DEBUG=False,
        FRONTEND_URL="http://localhost:3000",
    )
    assert prod_bad.validate_frontend_url()[0] is False
    prod_good = Settings(
        _env_file=None,
        APP_ENV="production",
        JWT_SECRET="prod_secret_key_with_more_than_32_characters",
        TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(),
        COOKIE_SECURE=True,
        DEBUG=False,
        FRONTEND_URL="https://app.socialsphere.com",
    )
    assert prod_good.validate_frontend_url() == (True, None)
    assert EmailService(prod_good).build_verification_email(name="U", token="tok_1")[1].find(
        "https://app.socialsphere.com/verify-email?token=tok_1"
    ) != -1

    # 6. Complete verification -> restricted actions unlock immediately with same token
    ver = await client.post("/api/v1/auth/verify-email", json={"token": captured["token"]})
    assert ver.status_code == 200
    assert ver.json()["message"] == "Email verified successfully!"

    post_ok = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={"description": "Unlocked post after email verification"},
    )
    assert post_ok.status_code == 201, post_ok.text

    x_ok = await client.get("/api/v1/connections/x/authorize", headers=headers)
    assert x_ok.status_code == 200, x_ok.text


@pytest.mark.asyncio
async def test_gmail_smtp_delivery_get_verify_redirect_unverified_views_and_r2_aliases(
    client: AsyncClient,
    verified_user_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import smtplib
    from unittest.mock import MagicMock

    from app.core.config import Settings, get_settings
    from app.core.exceptions import ExternalProviderException
    from app.services.email_service import EmailService

    # 1. Unverified user CAN view platforms, status-summary, settings, dashboard; blocked on connect/post
    unver = await verified_user_factory(email="smtp_unver@example.com", verified=False)
    assert (await client.get("/api/v1/connections/providers", headers=unver["headers"])).status_code == 200
    assert (await client.get("/api/v1/connections/status-summary", headers=unver["headers"])).status_code == 200
    assert (await client.get("/api/v1/settings", headers=unver["headers"])).status_code == 200

    # 2. SMTP TLS email delivery normalizes spaced Gmail App Password and sanitizes errors
    smtp_settings = Settings(
        _env_file=None,
        APP_NAME="Socialsphere",
        EMAIL_PROVIDER="smtp",
        SMTP_HOST="smtp.gmail.com",
        SMTP_PORT=587,
        SMTP_USERNAME="socialsphere9326@gmail.com",
        SMTP_PASSWORD="abcd efgh ijkl mnop",
        SMTP_USE_TLS=True,
        EMAIL_FROM="socialsphere9326@gmail.com",
        EMAIL_FROM_NAME="Socialsphere",
    )
    assert smtp_settings.email_configured is True
    svc = EmailService(smtp_settings)
    subj, html_body, text_body = svc.build_verification_email(name="Sam", token="tok_xyz_1234567890")
    assert subj == "Verify your email address — Socialsphere"
    assert "Welcome to Socialsphere!" in html_body
    assert ">Verify Email Address</a>" in html_body
    assert "http://localhost:3000/verify-email?token=tok_xyz_1234567890" in text_body

    mock_server = MagicMock()
    mock_smtp_cls = MagicMock()
    mock_smtp_cls.return_value.__enter__.return_value = mock_server
    with patch("smtplib.SMTP", mock_smtp_cls):
        res = svc.send_email_sync(
            to_email="sam@example.com",
            subject=subj,
            html_body=html_body,
            text_body=text_body,
        )
        assert res["delivered"] is True
        mock_server.starttls.assert_called_once()
        mock_server.login.assert_called_once_with("socialsphere9326@gmail.com", "abcdefghijklmnop")
        mock_server.send_message.assert_called_once()

    # SMTP auth failure raises ExternalProviderException without leaking password
    mock_bad_smtp = MagicMock()
    mock_bad_smtp.return_value.__enter__.return_value.login.side_effect = (
        smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted")
    )
    with patch("smtplib.SMTP", mock_bad_smtp):
        with pytest.raises(ExternalProviderException) as exc_info:
            svc.send_email_sync(
                to_email="sam@example.com",
                subject=subj,
                html_body=html_body,
                text_body=text_body,
            )
        assert "abcdefghijklmnop" not in exc_info.value.message
        assert exc_info.value.status_code == 502

    # 3. GET /api/v1/auth/verify-email redirects authenticated -> /dashboard, unauthenticated -> /login
    captured: list[str] = []

    def _cap_verify(*, to_email: str, subject: str, html_body: str, text_body: str) -> str:
        captured.append(text_body.split("token=")[1].splitlines()[0].strip())
        return "smtp-task-1"

    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_cap_verify):
        assert (await client.post("/api/v1/auth/send-verification", headers=unver["headers"])).status_code == 200

    # Authenticated caller gets redirected to dashboard
    redir_auth = await client.get(
        f"/api/v1/auth/verify-email?token={captured[0]}&redirect=true",
        headers=unver["headers"],
        follow_redirects=False,
    )
    assert redir_auth.status_code == 302
    assert redir_auth.headers["location"].startswith("http://localhost:3000/dashboard?verified=true")

    # Unauthenticated caller (fresh browser without session cookies) with a new token gets redirected to login
    unver2 = await verified_user_factory(email="smtp_unver2@example.com", verified=False)
    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_cap_verify):
        assert (await client.post("/api/v1/auth/send-verification", headers=unver2["headers"])).status_code == 200
    client.cookies.clear()
    redir_unauth = await client.get(
        f"/api/v1/auth/verify-email?token={captured[1]}&redirect=true",
        follow_redirects=False,
    )
    assert redir_unauth.status_code == 302
    assert redir_unauth.headers["location"].startswith("http://localhost:3000/login?verified=true")

    # Replay GET with redirect=true redirects cleanly to /verify-email error page with resend flag
    redir_err = await client.get(
        f"/api/v1/auth/verify-email?token={captured[1]}&redirect=true",
        follow_redirects=False,
    )
    assert redir_err.status_code == 302
    assert "status=error" in redir_err.headers["location"]
    assert "can_resend=true" in redir_err.headers["location"]

    # 4. R2 AliasChoices support R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY / R2_BUCKET_NAME & /integrations/r2/health
    r2_alias = Settings(
        _env_file=None,
        R2_ACCOUNT_ID="acc123",
        R2_ACCESS_KEY_ID="r2_id_val",
        R2_SECRET_ACCESS_KEY="r2_sec_val",
        R2_BUCKET_NAME="socialsphere-media",
    )
    assert r2_alias.r2_configured is True
    assert r2_alias.R2_BUCKET == "socialsphere-media"
    assert r2_alias.R2_ENDPOINT_URL == "https://acc123.r2.cloudflarestorage.com"

    get_settings.cache_clear()
    r2_health = await client.get("/api/v1/integrations/r2/health", headers=unver["headers"])
    assert r2_health.status_code == 200
    assert r2_health.json()["data"]["configured"] is True
    assert "test_r2_secret" not in r2_health.text


@pytest.mark.asyncio
async def test_check_email_and_flexible_signup_password(client: AsyncClient) -> None:
    avail = await client.get("/api/v1/auth/check-email", params={"email": "  FlexUser@Example.COM "})
    assert avail.status_code == 200, avail.text
    assert avail.json()["data"]["available"] is True
    assert avail.json()["data"]["registered"] is False
    assert avail.json()["data"]["message"] is None

    # Any password type without uppercase/numbers/8-char constraints is accepted on signup
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Flexible User",
            "email": "FlexUser@Example.COM",
            "password": "simple",
        },
    )
    assert reg.status_code == 201, reg.text
    assert reg.json()["data"]["user"]["email"] == "flexuser@example.com"

    # Inline check-email reports already used with normalized matching
    used = await client.get("/api/v1/auth/check-email", params={"email": "flexuser@example.com"})
    assert used.status_code == 200, used.text
    assert used.json()["data"]["available"] is False
    assert used.json()["data"]["registered"] is True
    assert used.json()["data"]["message"] == "This email is already registered. Please log in instead."

    # Logging in with that flexible password succeeds
    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "flexuser@example.com", "password": "simple"},
    )
    assert login.status_code == 200, login.text


@pytest.mark.asyncio
async def test_google_browser_redirect_flow_sets_cookies_and_check_email_detects_oauth_user(
    client: AsyncClient,
) -> None:
    start = await client.get(
        "/api/v1/auth/google/login",
        params={"redirect": "true", "redirect_to_frontend": "true"},
        follow_redirects=False,
    )
    assert start.status_code == 302, start.text
    auth_url = start.headers["location"]
    parsed_auth = urlparse(auth_url)
    qs = parse_qs(parsed_auth.query)
    state = qs["state"][0]
    nonce = qs["nonce"][0]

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
                "sub": "google-sub-browser-001",
                "email": "GoogleOAuthUser@Example.com",
                "email_verified": True,
                "name": "Google Browser Tester",
                "nonce": nonce,
            },
        ),
    ):
        cb = await client.get(
            f"/api/v1/auth/google/callback?code=g_browser_code&state={state}",
            follow_redirects=False,
        )
        assert cb.status_code == 302, cb.text
        assert cb.headers["location"].startswith("http://localhost:3000/auth/callback?status=success")

    # Inline signup email check also flags emails registered via Google OAuth
    used = await client.get(
        "/api/v1/auth/check-email", params={"email": "googleoauthuser@example.com"}
    )
    assert used.status_code == 200, used.text
    assert used.json()["data"]["available"] is False
    assert used.json()["data"]["registered"] is True
    assert used.json()["data"]["message"] == "This email is already registered. Please log in instead."


@pytest.mark.asyncio
async def test_orphaned_identity_cleaned_up_on_google_login_and_register(
    client: AsyncClient,
) -> None:
    db = get_db_manager().get_async_db()
    orphan_uid = ObjectId()
    await db[Collections.AUTH_IDENTITIES].insert_many(
        [
            {
                "user_id": orphan_uid,
                "provider": "google",
                "provider_user_id": "orphan-google-sub-777",
                "email": "orphan_google@example.com",
                "email_verified": True,
                "profile_data": {},
                "created_at": utc_now(),
                "updated_at": utc_now(),
            },
            {
                "user_id": ObjectId(),
                "provider": "local",
                "provider_user_id": "orphan_local@example.com",
                "email": "orphan_local@example.com",
                "email_verified": False,
                "profile_data": {},
                "created_at": utc_now(),
                "updated_at": utc_now(),
            },
        ]
    )

    # Orphaned local identity recovers cleanly on registration
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Orphan Local Recovery",
            "email": "orphan_local@example.com",
            "password": "pass",
        },
    )
    assert reg.status_code == 201, reg.text

    # Orphaned Google identity recovers cleanly on Google login
    start = await client.get(
        "/api/v1/auth/google/login",
        params={"redirect": "true", "redirect_to_frontend": "true"},
        follow_redirects=False,
    )
    qs = parse_qs(urlparse(start.headers["location"]).query)
    mock_token_resp = MagicMock(spec=httpx.Response)
    mock_token_resp.status_code = 200
    mock_token_resp.json.return_value = {
        "access_token": "g_acc",
        "id_token": "mock.jwt.token",
    }
    with (
        patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_token_resp)),
        patch(
            "google.oauth2.id_token.verify_oauth2_token",
            return_value={
                "iss": "https://accounts.google.com",
                "aud": "google_test_id",
                "sub": "orphan-google-sub-777",
                "email": "orphan_google@example.com",
                "email_verified": True,
                "name": "Recovered Google User",
                "nonce": qs["nonce"][0],
            },
        ),
    ):
        cb = await client.get(
            f"/api/v1/auth/google/callback?code=g_code&state={qs['state'][0]}",
            follow_redirects=False,
        )
        assert cb.status_code == 302, cb.text
        assert cb.headers["location"].startswith("http://localhost:3000/auth/callback?status=success")


@pytest.mark.asyncio
async def test_resend_keeps_prior_unexpired_link_valid_until_verified(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    unver = await verified_user_factory(email="multiresend@example.com", verified=False)
    headers = unver["headers"]
    tokens: list[str] = []

    def _cap(*, to_email: str, subject: str, html_body: str, text_body: str) -> str:
        tokens.append(text_body.split("token=")[1].splitlines()[0].strip())
        return f"task-{len(tokens)}"

    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_cap):
        assert (await client.post("/api/v1/auth/send-verification", headers=headers)).status_code == 200
        # Clear Redis cooldown to simulate requesting a resend from another tab/screen
        from app.core.redis import get_redis_manager

        await get_redis_manager().get_async_client().delete(
            f"verify_cooldown:{unver['user']['id']}"
        )
        assert (await client.post("/api/v1/auth/send-verification", headers=headers)).status_code == 200

    assert len(tokens) == 2

    # Clicking the first unexpired email verifies cleanly
    v1 = await client.post("/api/v1/auth/verify-email", json={"token": tokens[0]})
    assert v1.status_code == 200, v1.text
    assert v1.json()["data"]["is_verified"] is True

    # Remaining token is invalidated once account becomes verified
    v2 = await client.post("/api/v1/auth/verify-email", json={"token": tokens[1]})
    assert v2.status_code == 401
