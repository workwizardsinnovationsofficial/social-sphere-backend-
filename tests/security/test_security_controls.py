import hashlib
import hmac
import json
from typing import Any

import pytest
from app.core.config import Settings
from app.main import create_app
from cryptography.fernet import Fernet
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_unauthenticated_access_blocked_everywhere(client: AsyncClient) -> None:
    protected_gets = [
        "/api/v1/auth/me",
        "/api/v1/users/me",
        "/api/v1/dashboard",
        "/api/v1/connections",
        "/api/v1/media",
        "/api/v1/posts",
        "/api/v1/scheduling",
        "/api/v1/analytics",
        "/api/v1/notifications",
        "/api/v1/settings",
        "/api/v1/admin/health",
        "/api/v1/admin/users",
    ]
    for path in protected_gets:
        r = await client.get(path)
        assert r.status_code == 401, f"Expected 401 on GET {path}, got {r.status_code}"

    # Minimal public session endpoint exposes no private data
    sess = await client.get("/api/v1/auth/session")
    assert sess.status_code == 200
    assert sess.json()["data"]["is_authenticated"] is False
    assert sess.json()["data"]["user"] is None


@pytest.mark.asyncio
async def test_unverified_user_allowed_limited_dashboard_but_blocked_from_features(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    ctx = await verified_user_factory(email="limited@example.com", verified=False)
    headers = ctx["headers"]

    # Limited dashboard access works
    dash = await client.get("/api/v1/dashboard", headers=headers)
    assert dash.status_code == 200
    assert dash.json()["data"]["is_verified"] is False
    assert dash.json()["data"]["show_verification_popup"] is True

    # All restricted features fail with 403 EMAIL_NOT_VERIFIED + show_verification_popup=true
    blocked_calls = [
        ("POST", "/api/v1/posts", {"description": "Hello"}),
        (
            "POST",
            "/api/v1/media/upload-url",
            {
                "filename": "pic.png",
                "content_type": "image/png",
                "file_size_bytes": 1000,
                "media_type": "image",
            },
        ),
        ("POST", "/api/v1/connections/facebook/authorize", {}),
        (
            "POST",
            "/api/v1/ai/generate",
            {"description": "Hello", "target_account_ids": ["65f000000000000000000001"]},
        ),
        (
            "POST",
            "/api/v1/posts/65f000000000000000000001/publish",
            {"confirm_publish": True, "expected_version": 1},
        ),
    ]
    for method, url, payload in blocked_calls:
        resp = await client.request(method, url, headers=headers, json=payload)
        assert resp.status_code == 403, f"Expected 403 on {method} {url}, got {resp.status_code}"
        err = resp.json()["error"]
        assert err["code"] == "EMAIL_NOT_VERIFIED"
        assert err["show_verification_popup"] is True


@pytest.mark.asyncio
async def test_idor_user_a_cannot_access_user_b_resources(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user_a = await verified_user_factory(email="usera@example.com")
    user_b = await verified_user_factory(email="userb@example.com")

    # User B creates a draft post & media folder
    post_b = await client.post(
        "/api/v1/posts",
        headers=user_b["headers"],
        json={"title": "B secret post", "description": "Secret draft"},
    )
    assert post_b.status_code == 201
    post_b_id = post_b.json()["data"]["id"]

    # User A cannot read, edit, delete, preview, publish, or stream SSE for User B's post
    assert (
        await client.get(f"/api/v1/posts/{post_b_id}", headers=user_a["headers"])
    ).status_code == 404
    assert (
        await client.patch(
            f"/api/v1/posts/{post_b_id}",
            headers=user_a["headers"],
            json={"version": 1, "description": "Hacked"},
        )
    ).status_code == 404
    assert (
        await client.delete(f"/api/v1/posts/{post_b_id}", headers=user_a["headers"])
    ).status_code == 404
    assert (
        await client.get(f"/api/v1/posts/{post_b_id}/previews", headers=user_a["headers"])
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/posts/{post_b_id}/publish",
            headers=user_a["headers"],
            json={"confirm_publish": True, "expected_version": 1},
        )
    ).status_code == 404
    assert (
        await client.get(
            f"/api/v1/publishing/posts/{post_b_id}/events?once=true",
            headers=user_a["headers"],
        )
    ).status_code == 404


@pytest.mark.asyncio
async def test_unauthorized_admin_and_mass_assignment_blocked(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    # Cannot self-assign admin role during registration
    mass_assign = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "Hacker",
            "email": "hacker@example.com",
            "password": "StrongPassword123!",
            "role": "admin",
        },
    )
    assert mass_assign.status_code == 422

    regular_user = await verified_user_factory(email="regular@example.com", role="user")
    assert (
        await client.get("/api/v1/admin/health", headers=regular_user["headers"])
    ).status_code == 403
    assert (
        await client.get("/api/v1/admin/users", headers=regular_user["headers"])
    ).status_code == 403

    admin_user = await verified_user_factory(email="admin@example.com", role="admin")
    admin_health = await client.get("/api/v1/admin/health", headers=admin_user["headers"])
    assert admin_health.status_code == 200
    assert admin_health.json()["data"]["mongodb"]["status"] == "connected"
    assert admin_health.json()["data"]["redis"]["status"] == "connected"


@pytest.mark.asyncio
async def test_csrf_protection_for_cookie_authenticated_requests(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    await verified_user_factory(email="csrf@example.com", password="CsrfPassword123!")
    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "csrf@example.com", "password": "CsrfPassword123!"},
    )
    csrf_token = login.json()["data"]["csrf_token"]

    # Cookie is now stored in client.cookies; POST without X-CSRF-Token must fail with 403 CSRF_ERROR
    no_csrf = await client.post("/api/v1/posts", json={"description": "Cookie attempt"})
    assert no_csrf.status_code == 403
    assert no_csrf.json()["error"]["code"] == "CSRF_ERROR"

    # With matching X-CSRF-Token header, succeeds!
    with_csrf = await client.post(
        "/api/v1/posts",
        headers={"X-CSRF-Token": csrf_token},
        json={"description": "Valid CSRF request"},
    )
    assert with_csrf.status_code == 201


@pytest.mark.asyncio
async def test_nosql_injection_rejected(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": {"$ne": None}, "password": {"$gt": ""}},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_redis_cache_isolation_between_users(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user_a = await verified_user_factory(email="cache_a@example.com")
    user_b = await verified_user_factory(email="cache_b@example.com")

    await client.post(
        "/api/v1/posts",
        headers=user_a["headers"],
        json={"description": "User A draft 1"},
    )

    dash_a = await client.get("/api/v1/dashboard", headers=user_a["headers"])
    dash_b = await client.get("/api/v1/dashboard", headers=user_b["headers"])
    assert dash_a.json()["data"]["total_drafts"] == 1
    assert dash_b.json()["data"]["total_drafts"] == 0


@pytest.mark.asyncio
async def test_webhook_signature_validation_and_replay_dedup(client: AsyncClient) -> None:
    payload_bytes = json.dumps({"object": "page", "entry": [{"id": "123"}]}).encode("utf-8")
    forged = await client.post(
        "/api/v1/webhooks/meta",
        content=payload_bytes,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=deadbeef"},
    )
    assert forged.status_code == 401

    valid_sig = "sha256=" + hmac.new(b"fb_test_secret", payload_bytes, hashlib.sha256).hexdigest()
    first = await client.post(
        "/api/v1/webhooks/meta",
        content=payload_bytes,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": valid_sig},
    )
    assert first.status_code == 200
    assert first.json()["data"]["duplicate"] is False

    replay = await client.post(
        "/api/v1/webhooks/meta",
        content=payload_bytes,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": valid_sig},
    )
    assert replay.status_code == 200
    assert replay.json()["data"]["duplicate"] is True


def test_production_disables_openapi_and_docs() -> None:
    prod_settings = Settings(
        APP_ENV="production",
        JWT_SECRET="prod_secret_key_with_more_than_32_characters",
        TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(),
        COOKIE_SECURE=True,
        DEBUG=False,
        ENABLE_API_DOCS=True,
    )
    assert prod_settings.docs_enabled is False
    prod_app = create_app(prod_settings)
    assert prod_app.docs_url is None
    assert prod_app.redoc_url is None
    assert prod_app.openapi_url is None
