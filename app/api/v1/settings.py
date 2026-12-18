from typing import Any

from fastapi import APIRouter, Depends, Request
from pymongo.asynchronous.database import AsyncDatabase

from app.core.redis import RedisManager
from app.dependencies import get_db, get_redis, require_authenticated_user
from app.schemas.common import ok_response
from app.schemas.user import UpdateSettingsRequest
from app.services.user_service import UserService

router = APIRouter(prefix="/settings", tags=["Settings"])


@router.get("")
async def get_settings(
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
) -> dict[str, Any]:
    service = UserService(db, redis_mgr)
    data = await service.get_settings(user)
    return ok_response(data.model_dump(mode="json"), message="Settings retrieved.", request=request)


@router.patch("")
async def update_settings(
    payload: UpdateSettingsRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
) -> dict[str, Any]:
    service = UserService(db, redis_mgr)
    data = await service.update_settings(user, payload)
    return ok_response(data.model_dump(mode="json"), message="Settings updated.", request=request)
