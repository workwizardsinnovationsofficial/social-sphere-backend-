from typing import Any

from fastapi import Depends, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.constants import ErrorCode
from app.core.database import DatabaseManager, get_db_manager
from app.core.exceptions import ForbiddenException, UnauthorizedException
from app.core.permissions import (
    assert_active_user,
    assert_admin_user,
    assert_resource_owner,
    assert_verified_user,
)
from app.core.redis import RedisManager, get_redis_manager
from app.core.security import decode_access_token, verify_csrf_token
from app.repositories.user_repository import SessionRepository, UserRepository

_UNSAFE_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
bearer_scheme = HTTPBearer(
    auto_error=False,
    description=(
        "Enter your Socialsphere JWT access token obtained from "
        "/api/v1/auth/login or /api/v1/auth/google/exchange-code."
    ),
)


def get_db(db_mgr: DatabaseManager = Depends(get_db_manager)) -> AsyncDatabase:
    return db_mgr.get_async_db()


def get_redis(redis_mgr: RedisManager = Depends(get_redis_manager)) -> RedisManager:
    return redis_mgr


def enforce_csrf_if_cookie_auth(request: Request, settings: Settings) -> None:
    """Enforce CSRF double-submit token validation for cookie-authenticated state changes."""
    if request.method.upper() not in _UNSAFE_HTTP_METHODS:
        return
    cookie_csrf = request.cookies.get(settings.CSRF_COOKIE_NAME)
    header_csrf = request.headers.get(settings.CSRF_HEADER_NAME)
    if not verify_csrf_token(cookie_csrf, header_csrf):
        raise ForbiddenException(
            message="CSRF token missing or invalid.",
            code=ErrorCode.CSRF_ERROR,
        )


def _extract_token_and_mode(
    request: Request,
    settings: Settings,
    bearer_creds: HTTPAuthorizationCredentials | None = None,
) -> tuple[str | None, bool]:
    """Return (jwt_token, is_cookie_auth)."""
    if bearer_creds is not None and bearer_creds.credentials:
        return bearer_creds.credentials.strip(), False

    auth_header = request.headers.get("Authorization", "").strip()
    if auth_header:
        parts = auth_header.split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            return parts[1].strip(), False
        raise UnauthorizedException(message="Invalid Authorization header format.")

    cookie_token = request.cookies.get(settings.ACCESS_COOKIE_NAME)
    if cookie_token:
        return cookie_token, True
    return None, False


async def _resolve_authenticated_user(
    request: Request,
    db: AsyncDatabase,
    settings: Settings,
    *,
    bearer_creds: HTTPAuthorizationCredentials | None = None,
    allow_missing: bool = False,
) -> dict[str, Any] | None:
    token, is_cookie_auth = _extract_token_and_mode(request, settings, bearer_creds)
    if not token:
        if allow_missing:
            return None
        raise UnauthorizedException(message="Authentication credentials were not provided.")

    if is_cookie_auth:
        enforce_csrf_if_cookie_auth(request, settings)

    payload = decode_access_token(token, settings)
    user_id = str(payload["sub"])
    session_id = str(payload["sid"])

    session_repo = SessionRepository(db)
    session = await session_repo.find_active_by_id(session_id)
    if session is None or str(session.get("user_id")) != user_id:
        if allow_missing:
            return None
        raise UnauthorizedException(message="Session has expired or been revoked.")

    user_repo = UserRepository(db)
    user = await user_repo.find_safe_by_id(user_id)
    if user is None:
        if allow_missing:
            return None
        raise UnauthorizedException(message="User account no longer exists.")

    assert_active_user(user)
    request.state.rate_limit_user_id = str(user["_id"])
    request.state.session_id = session_id
    request.state.is_cookie_auth = is_cookie_auth
    return user


async def get_current_user(
    request: Request,
    bearer_creds: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    user = await _resolve_authenticated_user(
        request, db, settings, bearer_creds=bearer_creds, allow_missing=False
    )
    assert user is not None
    return user


async def get_optional_user(
    request: Request,
    bearer_creds: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any] | None:
    """Strictly used by session inspection endpoint; swallows invalid/absent credentials safely."""
    try:
        return await _resolve_authenticated_user(
            request, db, settings, bearer_creds=bearer_creds, allow_missing=True
        )
    except UnauthorizedException:
        return None


async def require_authenticated_user(
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    return user


async def require_active_user(
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    assert_active_user(user)
    return user


async def require_verified_user(
    user: dict[str, Any] = Depends(require_active_user),
) -> dict[str, Any]:
    assert_verified_user(user)
    return user


async def require_admin(
    user: dict[str, Any] = Depends(require_active_user),
) -> dict[str, Any]:
    assert_admin_user(user)
    assert_verified_user(user)
    return user


def require_resource_owner(
    resource: dict[str, Any] | None,
    user: dict[str, Any],
    *,
    owner_field: str = "user_id",
    not_found_message: str = "Resource not found",
) -> dict[str, Any]:
    return assert_resource_owner(
        resource,
        user["_id"],
        owner_field=owner_field,
        not_found_message=not_found_message,
    )
