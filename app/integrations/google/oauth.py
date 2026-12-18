from datetime import timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
from app.core.exceptions import ExternalProviderException
from app.integrations.base import OAuthTokenBundle
from app.utils.time import utc_now

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"


def build_google_auth_url(
    *,
    client_id: str,
    redirect_uri: str,
    scopes: list[str],
    state: str,
    code_challenge: str | None = None,
) -> str:
    params: dict[str, str] = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(scopes),
        "state": state,
        "access_type": "offline",
        "include_granted_scopes": "true",
        "prompt": "consent",
    }
    if code_challenge:
        params["code_challenge"] = code_challenge
        params["code_challenge_method"] = "S256"
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


async def exchange_google_code(
    *,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    code_verifier: str | None = None,
) -> OAuthTokenBundle:
    data: dict[str, str] = {
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    if code_verifier:
        data["code_verifier"] = code_verifier

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(GOOGLE_TOKEN_URL, data=data)
        if resp.status_code >= 400:
            raise ExternalProviderException(
                message="Google OAuth token exchange failed.",
                details={"status": resp.status_code},
            )
        payload: dict[str, Any] = resp.json()

    expires_in = int(payload.get("expires_in", 3600))
    return OAuthTokenBundle(
        access_token=payload["access_token"],
        refresh_token=payload.get("refresh_token"),
        token_type=payload.get("token_type", "Bearer"),
        expires_at=utc_now() + timedelta(seconds=expires_in),
        scopes=str(payload.get("scope", "")).split(),
        raw=payload,
    )


def _build_refresh_payload(
    client_id: str, client_secret: str, refresh_token: str
) -> dict[str, str]:
    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }


def _build_refresh_error(resp: httpx.Response) -> ExternalProviderException:
    err_msg = "Google token refresh failed."
    is_revoked = resp.status_code in (400, 401)
    try:
        err_json = resp.json()
    except (ValueError, TypeError):
        err_json = None
    if isinstance(err_json, dict) and err_json.get("error"):
        err_msg = (
            f"Google token refresh failed ({err_json.get('error')}): "
            f"{err_json.get('error_description') or 'Reconnect required.'}"
        )
    return ExternalProviderException(
        message=err_msg,
        status_code=401 if is_revoked else 502,
        details={"status": resp.status_code},
    )


async def refresh_google_token_async(
    *, client_id: str, client_secret: str, refresh_token: str
) -> OAuthTokenBundle:
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            GOOGLE_TOKEN_URL,
            data=_build_refresh_payload(client_id, client_secret, refresh_token),
        )
        if resp.status_code >= 400:
            raise _build_refresh_error(resp)
        payload = resp.json()
    expires_in = int(payload.get("expires_in", 3600))
    return OAuthTokenBundle(
        access_token=payload["access_token"],
        refresh_token=payload.get("refresh_token") or refresh_token,
        token_type=payload.get("token_type", "Bearer"),
        expires_at=utc_now() + timedelta(seconds=expires_in),
        scopes=str(payload.get("scope", "")).split(),
        raw=payload,
    )


def refresh_google_token_sync(
    *, client_id: str, client_secret: str, refresh_token: str
) -> OAuthTokenBundle:
    with httpx.Client(timeout=15.0) as client:
        resp = client.post(
            GOOGLE_TOKEN_URL,
            data=_build_refresh_payload(client_id, client_secret, refresh_token),
        )
        if resp.status_code >= 400:
            raise _build_refresh_error(resp)
        payload = resp.json()
    expires_in = int(payload.get("expires_in", 3600))
    return OAuthTokenBundle(
        access_token=payload["access_token"],
        refresh_token=payload.get("refresh_token") or refresh_token,
        token_type=payload.get("token_type", "Bearer"),
        expires_at=utc_now() + timedelta(seconds=expires_in),
        scopes=str(payload.get("scope", "")).split(),
        raw=payload,
    )
