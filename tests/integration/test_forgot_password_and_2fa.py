import re
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from app.core.config import get_settings
from app.core.database import Collections, get_db_manager
from app.core.redis import get_redis_manager
from app.core.security import verify_password
from app.utils.time import utc_now
from bson import ObjectId
from httpx import AsyncClient


def _extract_otp(text_body: str) -> str:
    match = re.search(r"code:\s*(\d{6})", text_body)
    if match:
        return match.group(1)
    fallback = re.search(r"\b(\d{6})\b", text_body)
    assert fallback is not None, f"Could not find 6-digit OTP in email body: {text_body}"
    return fallback.group(1)


@pytest.mark.asyncio
async def test_forgot_password_otp_security_and_edge_cases(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user_ctx = await verified_user_factory(
        email="SecurityUser@Example.com",
        password="InitialStrongPassword#1",
        verified=True,
    )
    db = get_db_manager().get_async_db()
    redis_client = get_redis_manager().get_async_client()

    sent_emails: list[dict[str, str]] = []

    def _capture(*, to_email: str, subject: str, html_body: str, text_body: str) -> str:
        sent_emails.append(
            {
                "to": to_email,
                "subject": subject,
                "html": html_body,
                "text": text_body,
            }
        )
        return f"task-{len(sent_emails)}"

    # 1. Unregistered email returns generic 200 anti-enumeration response & sends no email
    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_capture):
        unreg = await client.post(
            "/api/v1/auth/forgot-password",
            json={"email": "doesnotexist@example.com"},
        )
    assert unreg.status_code == 200
    unreg_data = unreg.json()["data"]
    assert unreg_data["sent"] is True
    assert unreg_data["challenge_id"]
    assert unreg_data["expires_in"] == 300
    assert unreg_data["resend_after"] == 60
    assert len(sent_emails) == 0

    # Submitting OTP against unregistered challenge_id fails generically
    unreg_verify = await client.post(
        "/api/v1/auth/forgot-password/verify-otp",
        json={"challenge_id": unreg_data["challenge_id"], "otp": "123456"},
    )
    assert unreg_verify.status_code == 401

    # 2. Registered email receives 6-digit OTP; response never leaks OTP; DB never stores plaintext OTP
    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_capture):
        fp1 = await client.post(
            "/api/v1/auth/forgot-password",
            json={"email": "  securityuser@example.com  "},
        )
    assert fp1.status_code == 200, fp1.text
    assert len(sent_emails) == 1
    otp1 = _extract_otp(sent_emails[0]["text"])
    assert otp1 not in fp1.text
    assert "Socialsphere" in sent_emails[0]["html"]
    assert "Never share this verification code" in sent_emails[0]["html"]
    assert "5 minutes" in sent_emails[0]["html"]

    challenge1_id = fp1.json()["data"]["challenge_id"]
    challenge1_doc = await db[Collections.AUTH_CHALLENGES].find_one({"challenge_id": challenge1_id})
    assert challenge1_doc is not None
    assert challenge1_doc["purpose"] == "password_reset"
    assert challenge1_doc["otp_digest"] != otp1
    assert otp1 not in str(challenge1_doc)

    # 3. 60s resend cooldown blocks immediate duplicate request
    cooldown_resp = await client.post(
        "/api/v1/auth/forgot-password",
        json={"email": "securityuser@example.com"},
    )
    assert cooldown_resp.status_code == 429

    # 4. After cooldown expires, resending generates new OTP & invalidates previous OTP
    await redis_client.flushdb()
    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_capture):
        fp2 = await client.post(
            "/api/v1/auth/forgot-password",
            json={"email": "securityuser@example.com"},
        )
    assert fp2.status_code == 200
    assert len(sent_emails) == 2
    otp2 = _extract_otp(sent_emails[1]["text"])
    challenge2_id = fp2.json()["data"]["challenge_id"]
    assert challenge2_id != challenge1_id

    # Previous OTP & challenge are invalidated
    old_verify = await client.post(
        "/api/v1/auth/forgot-password/verify-otp",
        json={"challenge_id": challenge1_id, "otp": otp1},
    )
    assert old_verify.status_code == 401

    # 5. Wrong-purpose OTP rejection (cannot use password_reset challenge on 2fa/verify-login)
    wrong_purpose = await client.post(
        "/api/v1/auth/2fa/verify-login",
        json={"challenge_id": challenge2_id, "otp": otp2},
    )
    assert wrong_purpose.status_code == 401

    # 6. Incorrect OTP increments attempts and locks after 5 attempts
    wrong_otp = "000000" if otp2 != "000000" else "999999"
    for i in range(4):
        bad = await client.post(
            "/api/v1/auth/forgot-password/verify-otp",
            json={"challenge_id": challenge2_id, "otp": wrong_otp},
        )
        assert bad.status_code == 401
        assert bad.json()["error"]["details"]["remaining_attempts"] == 4 - i

    fifth_bad = await client.post(
        "/api/v1/auth/forgot-password/verify-otp",
        json={"challenge_id": challenge2_id, "otp": wrong_otp},
    )
    assert fifth_bad.status_code == 429

    # Even correct OTP is now locked out on challenge2
    after_lock = await client.post(
        "/api/v1/auth/forgot-password/verify-otp",
        json={"challenge_id": challenge2_id, "otp": otp2},
    )
    assert after_lock.status_code == 429

    # 7. Expired OTP is rejected
    await redis_client.flushdb()
    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_capture):
        fp3 = await client.post(
            "/api/v1/auth/forgot-password",
            json={"email": "securityuser@example.com"},
        )
    assert fp3.status_code == 200
    otp3 = _extract_otp(sent_emails[2]["text"])
    challenge3_id = fp3.json()["data"]["challenge_id"]
    await db[Collections.AUTH_CHALLENGES].update_one(
        {"challenge_id": challenge3_id},
        {"$set": {"expires_at": utc_now() - timedelta(seconds=10)}},
    )
    exp_resp = await client.post(
        "/api/v1/auth/forgot-password/verify-otp",
        json={"challenge_id": challenge3_id, "otp": otp3},
    )
    assert exp_resp.status_code == 401
    assert exp_resp.json()["error"]["code"] == "OTP_EXPIRED"

    # 8. Valid OTP verification returns single-use reset_token (and no auth session tokens)
    await redis_client.flushdb()
    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_capture):
        fp4 = await client.post(
            "/api/v1/auth/forgot-password",
            json={"email": "securityuser@example.com"},
        )
    assert fp4.status_code == 200
    otp4 = _extract_otp(sent_emails[3]["text"])
    challenge4_id = fp4.json()["data"]["challenge_id"]

    ok_verify = await client.post(
        "/api/v1/auth/forgot-password/verify-otp",
        json={"challenge_id": challenge4_id, "otp": otp4},
    )
    assert ok_verify.status_code == 200
    v_data = ok_verify.json()["data"]
    assert v_data["verified"] is True
    assert "access_token" not in v_data
    assert "refresh_token" not in v_data
    reset_token = v_data["reset_token"]

    # Reuse of consumed OTP is rejected
    reuse_otp = await client.post(
        "/api/v1/auth/forgot-password/verify-otp",
        json={"challenge_id": challenge4_id, "otp": otp4},
    )
    assert reuse_otp.status_code == 401

    # 9. Password validation: mismatch, <12 chars, common password, invalid reset token
    mismatch_resp = await client.post(
        "/api/v1/auth/reset-password",
        json={
            "token": reset_token,
            "new_password": "ValidLongPassword#2026",
            "confirm_password": "DifferentLongPassword#2026",
        },
    )
    assert mismatch_resp.status_code == 422

    short_resp = await client.post(
        "/api/v1/auth/reset-password",
        json={"token": reset_token, "new_password": "Short1!"},
    )
    assert short_resp.status_code == 422

    common_resp = await client.post(
        "/api/v1/auth/reset-password",
        json={"token": reset_token, "new_password": "Password123!"},
    )
    assert common_resp.status_code == 422

    bad_tok_resp = await client.post(
        "/api/v1/auth/reset-password",
        json={"token": "invalid_reset_token_value_123456", "new_password": "ValidLongPassword#2026"},
    )
    assert bad_tok_resp.status_code == 401

    # 10. Successful password reset revokes all sessions, sends confirmation email, updates Argon2 hash
    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_capture):
        reset_ok = await client.post(
            "/api/v1/auth/reset-password",
            json={
                "token": reset_token,
                "new_password": "BrandNewLongSecurePassword#2026",
                "confirm_password": "BrandNewLongSecurePassword#2026",
            },
        )
    assert reset_ok.status_code == 200
    assert reset_ok.json()["message"] == (
        "Your password has been reset successfully. Please log in with your new password."
    )
    assert len(sent_emails) == 5
    assert "Password Was Changed" in sent_emails[4]["subject"]

    # Token cannot be reused
    reuse_reset = await client.post(
        "/api/v1/auth/reset-password",
        json={
            "token": reset_token,
            "new_password": "AnotherLongSecurePassword#2026",
            "confirm_password": "AnotherLongSecurePassword#2026",
        },
    )
    assert reuse_reset.status_code == 401

    # Previous session and refresh token are revoked
    assert (await client.get("/api/v1/auth/me", headers=user_ctx["headers"])).status_code == 401
    assert (
        await client.post("/api/v1/auth/refresh", json={"refresh_token": user_ctx["refresh_token"]})
    ).status_code == 401

    # Old password rejected, new password accepted
    assert (
        await client.post(
            "/api/v1/auth/login",
            json={"email": "securityuser@example.com", "password": "InitialStrongPassword#1"},
        )
    ).status_code == 401
    assert (
        await client.post(
            "/api/v1/auth/login",
            json={
                "email": "securityuser@example.com",
                "password": "BrandNewLongSecurePassword#2026",
            },
        )
    ).status_code == 200

    # Password hash updated in DB
    updated_user = await db[Collections.USERS].find_one({"_id": ObjectId(user_ctx["user"]["id"])})
    assert updated_user is not None
    assert verify_password("BrandNewLongSecurePassword#2026", updated_user["password_hash"])
    assert updated_user.get("password_changed_at") is not None


@pytest.mark.asyncio
async def test_forgot_password_does_not_modify_google_oauth_only_account(
    client: AsyncClient,
) -> None:
    db = get_db_manager().get_async_db()
    start = await client.get(
        "/api/v1/auth/google/login",
        params={"redirect": "true", "redirect_to_frontend": "true"},
        follow_redirects=False,
    )
    qs = parse_qs(urlparse(start.headers["location"]).query)

    mock_token_resp = MagicMock(spec=httpx.Response)
    mock_token_resp.status_code = 200
    mock_token_resp.json.return_value = {"access_token": "g_tok", "id_token": "mock.id.token"}

    with (
        patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_token_resp)),
        patch(
            "google.oauth2.id_token.verify_oauth2_token",
            return_value={
                "iss": "https://accounts.google.com",
                "aud": "google_test_id",
                "sub": "google-only-sub-999",
                "email": "googleonly@example.com",
                "email_verified": True,
                "name": "Google Only User",
                "nonce": qs["nonce"][0],
            },
        ),
    ):
        cb = await client.get(
            f"/api/v1/auth/google/callback?code=g_code&state={qs['state'][0]}",
            follow_redirects=False,
        )
    assert cb.status_code == 302

    with patch("app.services.email_service.EmailService.enqueue_email") as mock_send:
        fp = await client.post("/api/v1/auth/forgot-password", json={"email": "googleonly@example.com"})
    assert fp.status_code == 200
    mock_send.assert_not_called()

    user_doc = await db[Collections.USERS].find_one({"email_normalized": "googleonly@example.com"})
    assert user_doc is not None
    assert user_doc["password_hash"] is None
    assert await db[Collections.AUTH_CHALLENGES].count_documents({"user_id": user_doc["_id"]}) == 0


@pytest.mark.asyncio
async def test_two_step_verification_full_lifecycle_manual_and_google(
    client: AsyncClient,
    verified_user_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = get_db_manager().get_async_db()
    redis_client = get_redis_manager().get_async_client()

    # Unverified user cannot enable 2FA
    unver = await verified_user_factory(
        email="unver2fa@example.com",
        password="UnverPassword#2026",
        verified=False,
    )
    unver_status = await client.get("/api/v1/auth/2fa/status", headers=unver["headers"])
    assert unver_status.status_code == 200
    assert unver_status.json()["data"]["two_factor_enabled"] is False
    assert unver_status.json()["data"]["email_verified"] is False

    unver_req = await client.post(
        "/api/v1/auth/2fa/enable/request",
        headers=unver["headers"],
        json={"password": "UnverPassword#2026"},
    )
    assert unver_req.status_code == 422

    # Verified manual user
    user_ctx = await verified_user_factory(
        email="twofauser@example.com",
        password="TwoFaPassword#2026",
        verified=True,
    )
    headers = user_ctx["headers"]
    uid = ObjectId(user_ctx["user"]["id"])

    # Wrong password rejected when requesting enable 2FA
    bad_pw = await client.post(
        "/api/v1/auth/2fa/enable/request",
        headers=headers,
        json={"password": "WrongPassword#2026"},
    )
    assert bad_pw.status_code == 401

    # Email delivery failure returns 502 and leaves 2FA disabled & no dangling challenge
    with patch("app.services.email_service.EmailService.enqueue_email", return_value=None):
        fail_email = await client.post(
            "/api/v1/auth/2fa/enable/request",
            headers=headers,
            json={"password": "TwoFaPassword#2026"},
        )
    assert fail_email.status_code == 502
    assert await db[Collections.AUTH_CHALLENGES].count_documents({"user_id": uid}) == 0

    # Successful enable request sends OTP; before verification, 2FA remains disabled ("cancel" scenario)
    sent: list[dict[str, str]] = []

    def _cap(*, to_email: str, subject: str, html_body: str, text_body: str) -> str:
        sent.append({"subject": subject, "html": html_body, "text": text_body})
        return f"task-{len(sent)}"

    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_cap):
        en_req = await client.post(
            "/api/v1/auth/2fa/enable/request",
            headers=headers,
            json={"password": "TwoFaPassword#2026"},
        )
    assert en_req.status_code == 200
    en_challenge = en_req.json()["data"]["challenge_id"]
    en_otp = _extract_otp(sent[-1]["text"])

    status_before = await client.get("/api/v1/auth/2fa/status", headers=headers)
    assert status_before.json()["data"]["two_factor_enabled"] is False

    # Verify enable OTP -> enables 2FA in DB and sends confirmation email
    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_cap):
        en_ver = await client.post(
            "/api/v1/auth/2fa/enable/verify",
            headers=headers,
            json={"challenge_id": en_challenge, "otp": en_otp},
        )
    assert en_ver.status_code == 200
    assert en_ver.json()["data"]["two_factor_enabled"] is True
    assert en_ver.json()["data"]["two_factor_updated_at"] is not None
    assert "Two-Step Verification Enabled" in sent[-1]["subject"]

    # Persistence check
    persisted = await client.get("/api/v1/auth/2fa/status", headers=headers)
    assert persisted.json()["data"]["two_factor_enabled"] is True

    # Manual login now returns requires_2fa=True and NO tokens/cookies
    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_cap):
        login_2fa = await client.post(
            "/api/v1/auth/login",
            json={"email": "twofauser@example.com", "password": "TwoFaPassword#2026"},
        )
    assert login_2fa.status_code == 200
    l_body = login_2fa.json()
    assert l_body["requires_2fa"] is True
    assert l_body["challenge_id"]
    assert l_body["expires_in"] == 300
    assert l_body["data"]["is_authenticated"] is False
    assert l_body["data"]["access_token"] is None
    assert l_body["data"]["refresh_token"] is None
    assert "sh_access_token" not in login_2fa.cookies

    login_challenge_id = l_body["challenge_id"]
    login_otp = _extract_otp(sent[-1]["text"])

    # Protected APIs blocked without completing 2FA (clear client cookies from earlier fixture calls)
    client.cookies.clear()
    assert (await client.get("/api/v1/dashboard")).status_code == 401
    assert (await client.get("/api/v1/auth/me")).status_code == 401

    # Incorrect login OTP rejected
    wrong_login_otp = "000000" if login_otp != "000000" else "999999"
    bad_2fa = await client.post(
        "/api/v1/auth/2fa/verify-login",
        json={"challenge_id": login_challenge_id, "otp": wrong_login_otp},
    )
    assert bad_2fa.status_code == 401

    # Resend cooldown enforced within 60s
    early_resend = await client.post(
        "/api/v1/auth/2fa/resend-otp",
        json={"challenge_id": login_challenge_id},
    )
    assert early_resend.status_code == 429

    # Simulate 60s elapsed on challenge and test resend
    await db[Collections.AUTH_CHALLENGES].update_one(
        {"challenge_id": login_challenge_id},
        {"$set": {"last_sent_at": utc_now() - timedelta(seconds=65)}},
    )
    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_cap):
        ok_resend = await client.post(
            "/api/v1/auth/2fa/resend-otp",
            json={"challenge_id": login_challenge_id},
        )
    assert ok_resend.status_code == 200
    resent_login_otp = _extract_otp(sent[-1]["text"])

    # Previous login OTP invalidated by resend
    if login_otp != resent_login_otp:
        old_login_attempt = await client.post(
            "/api/v1/auth/2fa/verify-login",
            json={"challenge_id": login_challenge_id, "otp": login_otp},
        )
        assert old_login_attempt.status_code == 401

    # Correct login OTP issues full access & refresh tokens
    complete_login = await client.post(
        "/api/v1/auth/2fa/verify-login",
        json={"challenge_id": login_challenge_id, "otp": resent_login_otp},
    )
    assert complete_login.status_code == 200
    c_data = complete_login.json()["data"]
    assert c_data["is_authenticated"] is True
    assert c_data["access_token"]
    assert c_data["refresh_token"]

    new_headers = {"Authorization": f"Bearer {c_data['access_token']}"}
    assert (await client.get("/api/v1/dashboard", headers=new_headers)).status_code == 200

    # Disable 2FA: wrong OTP keeps 2FA enabled; valid OTP disables it
    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_cap):
        dis_req = await client.post(
            "/api/v1/auth/2fa/disable/request",
            headers=new_headers,
            json={"password": "TwoFaPassword#2026"},
        )
    assert dis_req.status_code == 200
    dis_challenge = dis_req.json()["data"]["challenge_id"]
    dis_otp = _extract_otp(sent[-1]["text"])

    bad_dis = await client.post(
        "/api/v1/auth/2fa/disable/verify",
        headers=new_headers,
        json={"challenge_id": dis_challenge, "otp": "000000" if dis_otp != "000000" else "999999"},
    )
    assert bad_dis.status_code == 401
    assert (await client.get("/api/v1/auth/2fa/status", headers=new_headers)).json()["data"][
        "two_factor_enabled"
    ] is True

    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_cap):
        ok_dis = await client.post(
            "/api/v1/auth/2fa/disable/verify",
            headers=new_headers,
            json={"challenge_id": dis_challenge, "otp": dis_otp},
        )
    assert ok_dis.status_code == 200
    assert ok_dis.json()["data"]["two_factor_enabled"] is False
    assert "Two-Step Verification Disabled" in sent[-1]["subject"]

    # Google OAuth user: enable via Google reauth, then Google login requires 2FA!
    await redis_client.flushdb()
    g_start = await client.get(
        "/api/v1/auth/google/login",
        params={"redirect": "true", "redirect_to_frontend": "true"},
        follow_redirects=False,
    )
    g_qs = parse_qs(urlparse(g_start.headers["location"]).query)
    mock_tok = MagicMock(spec=httpx.Response)
    mock_tok.status_code = 200
    mock_tok.json.return_value = {"access_token": "g_acc", "id_token": "mock.id"}
    g_claims = {
        "iss": "https://accounts.google.com",
        "aud": "google_test_id",
        "sub": "google-2fa-sub-001",
        "email": "google2fa@example.com",
        "email_verified": True,
        "name": "Google 2FA User",
        "nonce": g_qs["nonce"][0],
    }
    with (
        patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_tok)),
        patch("google.oauth2.id_token.verify_oauth2_token", return_value=g_claims),
    ):
        g_cb = await client.get(
            f"/api/v1/auth/google/callback?code=gc1&state={g_qs['state'][0]}",
            follow_redirects=False,
        )
    assert g_cb.status_code == 302
    g_sess = await client.get("/api/v1/auth/session")
    assert g_sess.json()["data"]["is_authenticated"] is True
    g_headers = {"Authorization": f"Bearer {g_sess.json()['data'].get('access_token') or ''}"}
    # Cookie-based auth requires CSRF token for POST, so fetch CSRF from cookies
    g_csrf = client.cookies.get("sh_csrf_token")
    g_post_headers = {"X-CSRF-Token": g_csrf} if g_csrf else g_headers

    # Google reauth endpoint
    reauth_start = await client.get("/api/v1/auth/google/reauth", params={"redirect": "false"})
    assert reauth_start.status_code == 200
    reauth_qs = parse_qs(urlparse(reauth_start.json()["data"]["authorization_url"]).query)
    reauth_claims = {**g_claims, "nonce": reauth_qs["nonce"][0]}
    with (
        patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_tok)),
        patch("google.oauth2.id_token.verify_oauth2_token", return_value=reauth_claims),
    ):
        reauth_cb = await client.get(
            f"/api/v1/auth/google/callback?code=gc_reauth&state={reauth_qs['state'][0]}",
            follow_redirects=False,
        )
    assert reauth_cb.status_code == 302
    reauth_loc = urlparse(reauth_cb.headers["location"])
    reauth_token = parse_qs(reauth_loc.query)["reauth_token"][0]

    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_cap):
        g_en_req = await client.post(
            "/api/v1/auth/2fa/enable/request",
            headers=g_post_headers,
            json={"reauth_token": reauth_token},
        )
    assert g_en_req.status_code == 200, g_en_req.text
    g_en_otp = _extract_otp(sent[-1]["text"])
    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_cap):
        g_en_ver = await client.post(
            "/api/v1/auth/2fa/enable/verify",
            headers=g_post_headers,
            json={"challenge_id": g_en_req.json()["data"]["challenge_id"], "otp": g_en_otp},
        )
    assert g_en_ver.status_code == 200
    assert g_en_ver.json()["data"]["two_factor_enabled"] is True

    # Now sign out and log in again with Google -> MUST redirect to 2fa_required without issuing cookies!
    client.cookies.clear()
    g_start2 = await client.get(
        "/api/v1/auth/google/login",
        params={"redirect": "true", "redirect_to_frontend": "true"},
        follow_redirects=False,
    )
    g_qs2 = parse_qs(urlparse(g_start2.headers["location"]).query)
    g_claims2 = {**g_claims, "nonce": g_qs2["nonce"][0]}
    with (
        patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_tok)),
        patch("google.oauth2.id_token.verify_oauth2_token", return_value=g_claims2),
        patch("app.services.email_service.EmailService.enqueue_email", side_effect=_cap),
    ):
        g_cb2 = await client.get(
            f"/api/v1/auth/google/callback?code=gc2&state={g_qs2['state'][0]}",
            follow_redirects=False,
        )
    assert g_cb2.status_code == 302
    assert "status=2fa_required" in g_cb2.headers["location"]
    assert "sh_access_token" not in g_cb2.cookies
    g_2fa_challenge = parse_qs(urlparse(g_cb2.headers["location"]).query)["challenge_id"][0]
    g_2fa_otp = _extract_otp(sent[-1]["text"])

    # Protected route blocked before OTP verification
    assert (await client.get("/api/v1/dashboard")).status_code == 401

    g_2fa_complete = await client.post(
        "/api/v1/auth/2fa/verify-login",
        json={"challenge_id": g_2fa_challenge, "otp": g_2fa_otp},
    )
    assert g_2fa_complete.status_code == 200
    assert g_2fa_complete.json()["data"]["is_authenticated"] is True
    assert g_2fa_complete.json()["data"]["access_token"]
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_swagger_openapi_includes_forgot_password_and_2fa_endpoints(
    client: AsyncClient,
) -> None:
    docs = await client.get("/docs")
    assert docs.status_code == 200

    openapi = await client.get("/openapi.json")
    assert openapi.status_code == 200
    paths = openapi.json()["paths"]
    expected = [
        "/api/v1/auth/forgot-password",
        "/api/v1/auth/forgot-password/verify-otp",
        "/api/v1/auth/reset-password",
        "/api/v1/auth/login",
        "/api/v1/auth/2fa/verify-login",
        "/api/v1/auth/2fa/resend-otp",
        "/api/v1/auth/2fa/status",
        "/api/v1/auth/2fa/enable/request",
        "/api/v1/auth/2fa/enable/verify",
        "/api/v1/auth/2fa/disable/request",
        "/api/v1/auth/2fa/disable/verify",
        "/api/v1/auth/google/reauth",
    ]
    for path in expected:
        assert path in paths, f"Missing OpenAPI path: {path}"
