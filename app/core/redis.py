import json
import secrets
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import redis
import redis.asyncio as aioredis

from app.core.config import Settings, get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_RELEASE_LOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""

_EXTEND_LOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("pexpire", KEYS[1], ARGV[2])
else
    return 0
end
"""


def user_cache_key(user_id: str, namespace: str, key: str) -> str:
    """Build a strictly user-isolated cache key to prevent cross-user data leakage."""
    return f"cache:u:{user_id}:{namespace}:{key}"


def user_events_channel(user_id: str) -> str:
    """Build a user-scoped Redis Pub/Sub channel name for live publishing updates."""
    return f"events:user:{user_id}"


class RedisManager:
    """Manages async Redis client (FastAPI/SSE) and sync Redis client (Celery workers)."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._async_client: aioredis.Redis | None = None
        self._sync_client: redis.Redis | None = None

    def get_async_client(self) -> aioredis.Redis:
        if self._async_client is None:
            self._async_client = aioredis.from_url(
                self._settings.REDIS_URL,
                encoding="utf-8",
                decode_responses=True,
                max_connections=100,
                socket_connect_timeout=5,
                socket_timeout=5,
            )
        return self._async_client

    async def ping_async(self) -> bool:
        client = self.get_async_client()
        return bool(await client.ping())

    async def close_async(self) -> None:
        if self._async_client is not None:
            await self._async_client.aclose()
            self._async_client = None

    def get_sync_client(self) -> redis.Redis:
        if self._sync_client is None:
            self._sync_client = redis.from_url(
                self._settings.REDIS_URL,
                encoding="utf-8",
                decode_responses=True,
                max_connections=50,
                socket_connect_timeout=5,
                socket_timeout=5,
            )
        return self._sync_client

    def close_sync(self) -> None:
        if self._sync_client is not None:
            self._sync_client.close()
            self._sync_client = None

    @asynccontextmanager
    async def distributed_lock(
        self,
        lock_name: str,
        *,
        ttl_seconds: int = 30,
    ) -> AsyncIterator[bool]:
        """Acquire a safe Redis distributed lock with unique owner token."""
        client = self.get_async_client()
        token = secrets.token_hex(16)
        full_key = f"lock:{lock_name}"
        acquired = bool(await client.set(full_key, token, nx=True, ex=ttl_seconds))
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    await client.eval(_RELEASE_LOCK_LUA, 1, full_key, token)
                except Exception as exc:
                    logger.warning("redis_lock_release_failed", key=full_key, error=str(exc))

    @contextmanager
    def sync_distributed_lock(
        self,
        lock_name: str,
        *,
        ttl_seconds: int = 30,
    ) -> Iterator[tuple[bool, str]]:
        """Synchronous distributed lock for Celery workers with owner verification."""
        client = self.get_sync_client()
        token = secrets.token_hex(16)
        full_key = f"lock:{lock_name}"
        acquired = bool(client.set(full_key, token, nx=True, ex=ttl_seconds))
        try:
            yield acquired, token
        finally:
            if acquired:
                try:
                    client.eval(_RELEASE_LOCK_LUA, 1, full_key, token)
                except Exception as exc:
                    logger.warning("redis_sync_lock_release_failed", key=full_key, error=str(exc))

    def extend_sync_lock(self, lock_name: str, token: str, ttl_seconds: int = 30) -> bool:
        client = self.get_sync_client()
        full_key = f"lock:{lock_name}"
        return bool(client.eval(_EXTEND_LOCK_LUA, 1, full_key, token, ttl_seconds * 1000))

    async def check_rate_limit(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int,
    ) -> tuple[bool, int, int]:
        """Atomic fixed-window Redis rate limiter returning (allowed, remaining, retry_after)."""
        client = self.get_async_client()
        full_key = f"rl:{key}"
        pipe = client.pipeline(transaction=True)
        pipe.incr(full_key)
        pipe.ttl(full_key)
        count, ttl = await pipe.execute()
        if count == 1 or ttl == -1:
            await client.expire(full_key, window_seconds)
            ttl = window_seconds
        allowed = int(count) <= limit
        remaining = max(0, limit - int(count))
        retry_after = max(1, int(ttl)) if not allowed else 0
        return allowed, remaining, retry_after

    def check_sync_rate_limit(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: int,
    ) -> tuple[bool, int, int]:
        client = self.get_sync_client()
        full_key = f"rl:{key}"
        pipe = client.pipeline(transaction=True)
        pipe.incr(full_key)
        pipe.ttl(full_key)
        count, ttl = pipe.execute()
        if count == 1 or ttl == -1:
            client.expire(full_key, window_seconds)
            ttl = window_seconds
        allowed = int(count) <= limit
        remaining = max(0, limit - int(count))
        retry_after = max(1, int(ttl)) if not allowed else 0
        return allowed, remaining, retry_after

    async def get_user_cache(self, user_id: str, namespace: str, key: str) -> Any | None:
        raw = await self.get_async_client().get(user_cache_key(user_id, namespace, key))
        if raw is None:
            return None
        return json.loads(raw)

    async def set_user_cache(
        self,
        user_id: str,
        namespace: str,
        key: str,
        value: Any,
        *,
        ttl_seconds: int = 60,
    ) -> None:
        await self.get_async_client().set(
            user_cache_key(user_id, namespace, key),
            json.dumps(value, default=str),
            ex=ttl_seconds,
        )

    async def invalidate_user_cache(self, user_id: str, namespace: str | None = None) -> None:
        client = self.get_async_client()
        pattern = f"cache:u:{user_id}:{namespace}:*" if namespace else f"cache:u:{user_id}:*"
        keys = [k async for k in client.scan_iter(match=pattern, count=100)]
        if keys:
            await client.delete(*keys)

    async def publish_user_event(
        self, user_id: str, event_type: str, payload: dict[str, Any]
    ) -> None:
        message = json.dumps({"event": event_type, "data": payload}, default=str)
        await self.get_async_client().publish(user_events_channel(user_id), message)

    def publish_user_event_sync(
        self, user_id: str, event_type: str, payload: dict[str, Any]
    ) -> None:
        message = json.dumps({"event": event_type, "data": payload}, default=str)
        self.get_sync_client().publish(user_events_channel(user_id), message)


_redis_manager: RedisManager | None = None


def get_redis_manager() -> RedisManager:
    global _redis_manager
    if _redis_manager is None:
        _redis_manager = RedisManager()
    return _redis_manager


def reset_redis_manager() -> None:
    global _redis_manager
    _redis_manager = None
