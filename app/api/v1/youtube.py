from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.permissions import assert_resource_owner
from app.core.redis import RedisManager
from app.dependencies import get_db, get_redis, require_verified_user
from app.enums.social import SocialPlatform
from app.integrations.youtube.adapter import YouTubeAdapter
from app.repositories.social_repository import SocialAccountRepository
from app.schemas.common import ok_response
from app.services.oauth_service import OAuthConnectionService
from app.services.token_service import TokenService

router = APIRouter(prefix="/youtube", tags=["YouTube"])


@router.get(
    "/status",
    summary="Get YouTube integration & connected channel status",
    description=(
        "Reports YouTube OAuth credential availability (separate from Google website login) "
        "and lists the authenticated user's connected YouTube channels."
    ),
)
async def get_youtube_status(
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    adapter = YouTubeAdapter(settings)
    oauth_svc = OAuthConnectionService(db, redis_mgr, settings)
    accounts = await oauth_svc.list_connections(user["_id"], platform=SocialPlatform.YOUTUBE)
    return ok_response(
        {
            "platform": "youtube",
            "configured": adapter.is_configured(),
            "availability_status": "configured"
            if adapter.is_configured()
            else "missing_client_secret",
            "redirect_uri": settings.YOUTUBE_REDIRECT_URI,
            "default_privacy_status": "private",
            "connected_channels": [a.model_dump(mode="json") for a in accounts],
        },
        message="YouTube integration status retrieved.",
        request=request,
    )


@router.get(
    "/playlists",
    summary="List playlists belonging to a connected YouTube channel",
)
async def list_youtube_playlists(
    request: Request,
    account_id: str = Query(..., min_length=12),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    adapter = YouTubeAdapter(settings)
    adapter.ensure_configured()
    acct_doc = await SocialAccountRepository(db).find_owned_by_id(account_id, user["_id"])
    checked = assert_resource_owner(
        acct_doc, user["_id"], not_found_message="YouTube channel not found."
    )
    token = await TokenService(redis_mgr=redis_mgr, settings=settings).get_valid_access_token_async(
        db, user_id=user["_id"], account=checked
    )
    playlists = await adapter.list_playlists(token)
    return ok_response(playlists, message="YouTube playlists retrieved.", request=request)


@router.get(
    "/categories",
    summary="List assignable YouTube video categories",
)
async def list_youtube_categories(
    request: Request,
    account_id: str = Query(..., min_length=12),
    region_code: str = Query(default="IN", min_length=2, max_length=2),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    adapter = YouTubeAdapter(settings)
    adapter.ensure_configured()
    acct_doc = await SocialAccountRepository(db).find_owned_by_id(account_id, user["_id"])
    checked = assert_resource_owner(
        acct_doc, user["_id"], not_found_message="YouTube channel not found."
    )
    token = await TokenService(redis_mgr=redis_mgr, settings=settings).get_valid_access_token_async(
        db, user_id=user["_id"], account=checked
    )
    categories = await adapter.list_video_categories(token, region_code=region_code.upper())
    return ok_response(categories, message="YouTube categories retrieved.", request=request)


@router.delete(
    "/connections/{account_id}",
    summary="Disconnect a connected YouTube channel",
)
async def disconnect_youtube_channel(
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
    return ok_response(None, message="YouTube channel disconnected.", request=request)
