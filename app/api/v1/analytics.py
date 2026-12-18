from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.redis import RedisManager
from app.dependencies import get_db, get_redis, require_verified_user
from app.enums.social import SocialPlatform
from app.schemas.common import ok_response
from app.services.dashboard_service import DashboardService

router = APIRouter(prefix="/analytics", tags=["Analytics"])


@router.get("")
async def list_analytics(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    platform: SocialPlatform | None = Query(default=None),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = DashboardService(db, redis_mgr, settings)
    data = await service.list_analytics(
        user["_id"], page=page, page_size=page_size, platform=platform
    )
    return ok_response(data, message="Analytics retrieved.", request=request)


@router.post("/posts/{post_id}/sync")
async def sync_post_analytics(
    post_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = DashboardService(db, redis_mgr, settings)
    synced = await service.sync_post_analytics(user["_id"], post_id)
    return ok_response(
        [s.model_dump(mode="json") for s in synced],
        message="Analytics synchronized.",
        request=request,
    )
