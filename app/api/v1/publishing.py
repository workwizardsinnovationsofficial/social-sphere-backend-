import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.redis import RedisManager, user_events_channel
from app.dependencies import get_db, get_redis, require_verified_user
from app.enums.post import PostStatus
from app.schemas.common import ok_response
from app.services.publish_service import PublishService

router = APIRouter(prefix="/publishing", tags=["Publishing"])


@router.get("/jobs/{job_id}/attempts")
async def get_job_attempts(
    job_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PublishService(db, redis_mgr, settings)
    attempts = await service.list_job_attempts(user["_id"], job_id)
    return ok_response(attempts, message="Publish attempt history retrieved.", request=request)


@router.get("/events")
async def stream_user_publish_events(
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    redis_mgr: RedisManager = Depends(get_redis),
) -> StreamingResponse:
    """Authenticated user-wide Server-Sent Events stream for real-time History & Dashboard updates."""
    user_id_str = str(user["_id"])

    async def _user_event_generator() -> AsyncIterator[str]:
        yield f"event: connected\ndata: {json.dumps({'user_id': user_id_str})}\n\n"
        pubsub = redis_mgr.get_async_client().pubsub()
        channel = user_events_channel(user_id_str)
        await pubsub.subscribe(channel)
        try:
            while True:
                if await request.is_disconnected():
                    break
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=15.0)
                if msg is None:
                    yield ": heartbeat\n\n"
                    continue
                raw_data = msg.get("data")
                if not isinstance(raw_data, str):
                    continue
                try:
                    parsed = json.loads(raw_data)
                except json.JSONDecodeError:
                    continue
                event_name = parsed.get("event", "update")
                payload = parsed.get("data", {})
                yield f"event: {event_name}\ndata: {json.dumps(payload)}\n\n"
                await asyncio.sleep(0.05)
        finally:
            await pubsub.unsubscribe(channel)
            await pubsub.aclose()

    return StreamingResponse(
        _user_event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/posts/{post_id}/events")
async def stream_post_publish_events(
    post_id: str,
    request: Request,
    once: bool = Query(default=False),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> StreamingResponse:
    """Authenticated Server-Sent Events stream for live per-user publishing status."""
    service = PublishService(db, redis_mgr, settings)
    # Verify ownership upfront before opening SSE stream
    initial_snapshot = await service.get_publish_status(user["_id"], post_id)
    user_id_str = str(user["_id"])

    async def _event_generator() -> AsyncIterator[str]:
        # Always send fresh MongoDB snapshot on connect/reconnect
        yield f"event: snapshot\ndata: {json.dumps(initial_snapshot.model_dump(mode='json'))}\n\n"

        if once or initial_snapshot.post_status in (
            PostStatus.PUBLISHED,
            PostStatus.PARTIALLY_PUBLISHED,
            PostStatus.FAILED,
            PostStatus.CANCELLED,
        ):
            return

        pubsub = redis_mgr.get_async_client().pubsub()
        channel = user_events_channel(user_id_str)
        await pubsub.subscribe(channel)
        try:
            while True:
                if await request.is_disconnected():
                    break
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=15.0)
                if msg is None:
                    yield ": heartbeat\n\n"
                    continue
                raw_data = msg.get("data")
                if not isinstance(raw_data, str):
                    continue
                try:
                    parsed = json.loads(raw_data)
                except json.JSONDecodeError:
                    continue
                event_name = parsed.get("event", "update")
                payload = parsed.get("data", {})
                if payload.get("post_id") != post_id:
                    continue
                yield f"event: {event_name}\ndata: {json.dumps(payload)}\n\n"
                if event_name in ("post.completed", "post.partially_published"):
                    break
                await asyncio.sleep(0.05)
        finally:
            await pubsub.unsubscribe(channel)
            await pubsub.aclose()

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
