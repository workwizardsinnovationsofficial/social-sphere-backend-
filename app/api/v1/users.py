from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.redis import RedisManager
from app.dependencies import get_db, get_redis, require_authenticated_user
from app.schemas.common import ok_response
from app.schemas.user import DeleteAccountRequest, UpdateProfileRequest
from app.services.auth_service import AuthService, _user_doc_to_public
from app.services.user_service import UserService
from app.utils.pagination import build_page_meta

router = APIRouter(prefix="/users", tags=["Users"])


@router.get("/me")
async def get_profile(
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
) -> dict[str, Any]:
    return ok_response(
        _user_doc_to_public(user).model_dump(mode="json"),
        message="Profile retrieved.",
        request=request,
    )


@router.patch("/me")
async def update_profile(
    payload: UpdateProfileRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
) -> dict[str, Any]:
    service = UserService(db, redis_mgr)
    updated = await service.update_profile(user, payload)
    return ok_response(
        updated.model_dump(mode="json"),
        message="Profile updated successfully.",
        request=request,
    )


@router.get("/me/activity")
async def list_activity_history(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
) -> dict[str, Any]:
    service = UserService(db, redis_mgr)
    items, total = await service.list_activity_logs(user["_id"], page=page, page_size=page_size)
    return ok_response(
        {
            "items": items,
            "pagination": build_page_meta(page=page, page_size=page_size, total=total).model_dump(),
        },
        message="Activity history retrieved.",
        request=request,
    )


@router.get("/me/export")
async def export_data(
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
) -> dict[str, Any]:
    service = UserService(db, redis_mgr)
    exported = await service.export_user_data(user)
    return ok_response(exported, message="User data exported.", request=request)


@router.delete("/me")
async def delete_account(
    payload: DeleteAccountRequest,
    request: Request,
    response: Response,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    user_service = UserService(db, redis_mgr)
    await user_service.delete_account(user, payload)
    AuthService(db, redis_mgr, settings).clear_auth_cookies(response)
    return ok_response(None, message="Account deleted successfully.", request=request)
