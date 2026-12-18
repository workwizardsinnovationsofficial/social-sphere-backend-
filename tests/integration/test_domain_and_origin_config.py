"""Tests for Knora production domains (knora.in / api.knora.in) alongside preserved localhost ports."""

from types import SimpleNamespace
from typing import Any

import pytest
from app.core.config import Settings, get_settings
from httpx import ASGITransport, AsyncClient


def _fake_request(
    *,
    scheme: str = "http",
    netloc: str = "localhost:8000",
    headers: dict[str, str] | None = None,
) -> Any:
    return SimpleNamespace(
        url=SimpleNamespace(scheme=scheme, netloc=netloc),
        headers=headers or {},
    )


def test_settings_defaults_include_knora_and_localhost(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("ALLOWED_ORIGINS", "ALLOWED_HOSTS", "FRONTEND_URL", "BACKEND_URL"):
        monkeypatch.delenv(var, raising=False)
    s = Settings(_env_file=None)
    assert "https://knora.in" in s.ALLOWED_ORIGINS
    assert "https://www.knora.in" in s.ALLOWED_ORIGINS
    assert "https://api.knora.in" in s.ALLOWED_ORIGINS
    assert "http://localhost:3000" in s.ALLOWED_ORIGINS
    assert "http://localhost:8000" in s.ALLOWED_ORIGINS
    assert "http://127.0.0.1:8000" in s.ALLOWED_ORIGINS
    assert "api.knora.in" in s.ALLOWED_HOSTS
    assert "knora.in" in s.ALLOWED_HOSTS
    assert "localhost" in s.ALLOWED_HOSTS
    assert "127.0.0.1" in s.ALLOWED_HOSTS


def test_domain_resolvers_support_both_knora_and_localhost_safely() -> None:
    dev_settings = Settings(
        APP_ENV="development",
        FRONTEND_URL="https://knora.in",
        BACKEND_URL="https://api.knora.in",
        GOOGLE_REDIRECT_URI="https://api.knora.in/api/v1/auth/google/callback",
    )

    # Localhost requests stay on localhost ports
    local_req = _fake_request(
        scheme="http",
        netloc="127.0.0.1:8000",
        headers={"host": "127.0.0.1:8000", "origin": "http://localhost:3000"},
    )
    assert dev_settings.resolve_frontend_origin(local_req) == "http://localhost:3000"
    assert dev_settings.resolve_cookie_domain(local_req) is None
    assert (
        dev_settings.resolve_oauth_redirect_uri(
            default_uri=dev_settings.GOOGLE_REDIRECT_URI,
            callback_path="/api/v1/auth/google/callback",
            request=local_req,
        )
        == "http://localhost:8000/api/v1/auth/google/callback"
    )

    # Knora requests via api.knora.in / reverse proxy use knora.in domains
    prod_req = _fake_request(
        scheme="http",
        netloc="127.0.0.1:8000",
        headers={
            "x-forwarded-proto": "https",
            "x-forwarded-host": "api.knora.in",
            "origin": "https://knora.in",
        },
    )
    assert dev_settings.resolve_frontend_origin(prod_req) == "https://knora.in"
    assert dev_settings.resolve_cookie_domain(prod_req) == ".knora.in"
    assert (
        dev_settings.resolve_oauth_redirect_uri(
            default_uri=dev_settings.GOOGLE_REDIRECT_URI,
            callback_path="/api/v1/auth/google/callback",
            request=prod_req,
        )
        == "https://api.knora.in/api/v1/auth/google/callback"
    )

    # Untrusted Origin / Referer must never bypass allowlist -> falls back to FRONTEND_URL
    evil_req = _fake_request(
        headers={"host": "api.knora.in", "origin": "https://evil.example.com"},
    )
    assert dev_settings.resolve_frontend_origin(evil_req) == "https://knora.in"


@pytest.mark.asyncio
async def test_cors_and_trusted_hosts_allow_knora_and_localhost(test_app: Any) -> None:
    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="https://api.knora.in") as ac:
        preflight = await ac.options(
            "/api/v1/auth/session",
            headers={
                "Host": "api.knora.in",
                "Origin": "https://knora.in",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers.get("access-control-allow-origin") == "https://knora.in"

        local_preflight = await ac.options(
            "/api/v1/auth/session",
            headers={
                "Host": "localhost:8000",
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert local_preflight.status_code == 200
        assert (
            local_preflight.headers.get("access-control-allow-origin")
            == "http://localhost:3000"
        )

        sess = await ac.get("/api/v1/auth/session", headers={"Host": "api.knora.in"})
        assert sess.status_code == 200

    assert get_settings().FRONTEND_URL
