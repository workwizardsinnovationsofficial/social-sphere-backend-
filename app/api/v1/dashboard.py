from typing import Any

from fastapi import APIRouter, Depends, Request
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.redis import RedisManager
from app.dependencies import get_db, get_redis, require_authenticated_user
from app.schemas.common import ok_response
from app.services.dashboard_service import DashboardService

router = APIRouter(prefix="/dashboard", tags=["Dashboard"])


@router.get("")
async def get_dashboard(
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Authenticated users (including unverified users with limited access) receive dashboard summary."""
    service = DashboardService(db, redis_mgr, settings)
    summary = await service.get_dashboard_summary(user)
    return ok_response(summary, message="Dashboard summary retrieved.", request=request)
