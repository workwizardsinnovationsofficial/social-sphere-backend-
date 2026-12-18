from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Depends, Request
from redis.exceptions import RedisError

from app.core.config import Settings, get_settings
from app.core.constants import ErrorCode
from app.core.exceptions import ExternalProviderException, RateLimitException
from app.core.redis import RedisManager, get_redis_manager


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def rate_limit(
    bucket: str,
    *,
    limit: int | None = None,
    window_seconds: int = 60,
    per_user_if_authenticated: bool = True,
) -> Callable[..., Coroutine[Any, Any, None]]:
    """Dependency factory enforcing Redis-backed rate limits per IP or authenticated user."""

    async def _dependency(
        request: Request,
        settings: Settings = Depends(get_settings),
        redis_mgr: RedisManager = Depends(get_redis_manager),
    ) -> None:
        if not settings.RATE_LIMIT_ENABLED:
            return

        effective_limit = limit or settings.RATE_LIMIT_DEFAULT_PER_MINUTE
        user_id = getattr(request.state, "rate_limit_user_id", None)
        identifier = (
            f"u:{user_id}"
            if (per_user_if_authenticated and user_id)
            else f"ip:{_client_ip(request)}"
        )
        key = f"{bucket}:{identifier}"

        try:
            allowed, _, retry_after = await redis_mgr.check_rate_limit(
                key, limit=effective_limit, window_seconds=window_seconds
            )
        except RedisError as exc:
            raise ExternalProviderException(
                message="Session and rate-limit store is temporarily unavailable.",
                code=ErrorCode.PROVIDER_ERROR,
                status_code=503,
            ) from exc
        if not allowed:
            raise RateLimitException(retry_after=retry_after)

    return _dependency
