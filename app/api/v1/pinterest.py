import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import Field
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.permissions import assert_resource_owner
from app.core.redis import RedisManager
from app.dependencies import get_db, get_redis, require_verified_user
from app.enums.social import SocialPlatform
from app.integrations.pinterest.adapter import PinterestAdapter
from app.repositories.social_repository import SocialAccountRepository
from app.schemas.common import StrictRequestSchema, ok_response
from app.services.oauth_service import OAuthConnectionService
from app.services.token_service import TokenService

router = APIRouter(prefix="/pinterest", tags=["Pinterest"])


class CreatePinterestBoardRequest(StrictRequestSchema):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=500)
    privacy: str = Field(default="PROTECTED", pattern=r"^(PUBLIC|PROTECTED|SECRET)$")


class CreatePinterestPinRequest(StrictRequestSchema):
    account_id: str = Field(min_length=12, max_length=64)
    board_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=500)
    image_url: str = Field(min_length=8, max_length=1000)


@router.get(
    "/status",
    summary="Get Pinterest integration & connection status",
    description="Reports Pinterest trial access availability and the user's connected Pinterest accounts.",
)
async def get_pinterest_status(
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    adapter = PinterestAdapter(settings)
    oauth_svc = OAuthConnectionService(db, redis_mgr, settings)
    accounts = await oauth_svc.list_connections(user["_id"], platform=SocialPlatform.PINTEREST)
    return ok_response(
        {
            "platform": "pinterest",
            "configured": adapter.is_configured(),
            "enabled": settings.PINTEREST_ENABLED,
            "availability_status": "configured"
            if adapter.is_configured()
            else "trial_access_pending",
            "redirect_uri": settings.PINTEREST_REDIRECT_URI,
            "connected_accounts": [a.model_dump(mode="json") for a in accounts],
        },
        message="Pinterest status retrieved.",
        request=request,
    )


@router.get(
    "/boards",
    summary="List authorized Pinterest boards",
    description="Lists boards for a connected Pinterest account (returns 503 while trial access is pending).",
)
async def list_pinterest_boards(
    request: Request,
    account_id: str = Query(..., min_length=12),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    adapter = PinterestAdapter(settings)
    adapter.ensure_configured()

    acct_doc = await SocialAccountRepository(db).find_owned_by_id(account_id, user["_id"])
    checked = assert_resource_owner(
        acct_doc, user["_id"], not_found_message="Pinterest account not found."
    )
    token = await TokenService(redis_mgr=redis_mgr, settings=settings).get_valid_access_token_async(
        db, user_id=user["_id"], account=checked
    )
    boards = await adapter.list_boards(token)
    return ok_response(boards, message="Pinterest boards retrieved.", request=request)


@router.post(
    "/boards",
    status_code=201,
    summary="Create a Pinterest board",
    description="Creates a new Pinterest board (returns 503 while trial access is pending).",
)
async def create_pinterest_board(
    payload: CreatePinterestBoardRequest,
    request: Request,
    account_id: str = Query(..., min_length=12),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    adapter = PinterestAdapter(settings)
    adapter.ensure_configured()

    acct_doc = await SocialAccountRepository(db).find_owned_by_id(account_id, user["_id"])
    checked = assert_resource_owner(
        acct_doc, user["_id"], not_found_message="Pinterest account not found."
    )
    token = await TokenService(redis_mgr=redis_mgr, settings=settings).get_valid_access_token_async(
        db, user_id=user["_id"], account=checked
    )
    board = await adapter.create_board(
        token, name=payload.name, description=payload.description, privacy=payload.privacy
    )
    return ok_response(board, message="Pinterest board created.", request=request)


@router.get(
    "/boards/{board_id}/sections",
    summary="List sections belonging to a Pinterest board",
)
async def list_pinterest_board_sections(
    board_id: str,
    request: Request,
    account_id: str = Query(..., min_length=12),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    adapter = PinterestAdapter(settings)
    adapter.ensure_configured()
    acct_doc = await SocialAccountRepository(db).find_owned_by_id(account_id, user["_id"])
    checked = assert_resource_owner(
        acct_doc, user["_id"], not_found_message="Pinterest account not found."
    )
    token = await TokenService(redis_mgr=redis_mgr, settings=settings).get_valid_access_token_async(
        db, user_id=user["_id"], account=checked
    )
    sections = await adapter.list_board_sections(token, board_id=board_id)
    return ok_response(sections, message="Pinterest board sections retrieved.", request=request)


@router.post(
    "/pins",
    status_code=201,
    summary="Create a Pinterest Pin",
    description="Creates a Pin on a Pinterest board (returns 503 while trial access is pending).",
)
async def create_pinterest_pin(
    payload: CreatePinterestPinRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    adapter = PinterestAdapter(settings)
    adapter.ensure_configured()

    acct_doc = await SocialAccountRepository(db).find_owned_by_id(payload.account_id, user["_id"])
    checked = assert_resource_owner(
        acct_doc, user["_id"], not_found_message="Pinterest account not found."
    )
    token = await TokenService(redis_mgr=redis_mgr, settings=settings).get_valid_access_token_async(
        db, user_id=user["_id"], account=checked
    )
    outcome = await asyncio.to_thread(
        adapter.publish_post_sync,
        access_token=token,
        account=checked,
        snapshot={
            "board_id": payload.board_id,
            "title": payload.title,
            "caption": payload.description,
        },
        uploaded_media=[{"media_type": "image", "download_url": payload.image_url}],
    )
    return ok_response(
        {
            "success": outcome.success,
            "pin_id": outcome.external_post_id,
            "pin_url": outcome.external_post_url,
        },
        message="Pinterest Pin created.",
        request=request,
    )


@router.delete(
    "/connections/{account_id}",
    summary="Disconnect a Pinterest account",
)
async def disconnect_pinterest(
    account_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    await OAuthConnectionService(db, redis_mgr, settings).disconnect_connection(
        user["_id"], account_id
    )
    return ok_response(None, message="Pinterest account disconnected.", request=request)
