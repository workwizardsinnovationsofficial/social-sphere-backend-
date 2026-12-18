from typing import Any

from fastapi import APIRouter, Depends, Request
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.redis import RedisManager
from app.dependencies import get_db, get_redis, require_verified_user
from app.enums.social import SocialPlatform
from app.integrations.twitter.adapter import XAdapter
from app.schemas.common import ok_response
from app.services.oauth_service import OAuthConnectionService

router = APIRouter(prefix="/x", tags=["X"])


@router.get(
    "/status",
    summary="Get X (Twitter) OAuth 2.0 PKCE & connected account status",
    description=(
        "Reports X OAuth 2.0 configuration availability and connected X user accounts. "
        "Note: OAuth authentication does not guarantee paid publishing tier credits."
    ),
)
async def get_x_status(
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    adapter = XAdapter(settings)
    oauth_svc = OAuthConnectionService(db, redis_mgr, settings)
    accounts = await oauth_svc.list_connections(user["_id"], platform=SocialPlatform.X)
    return ok_response(
        {
            "platform": "x",
            "oauth_flow": "oauth2_pkce",
            "configured": adapter.is_configured(),
            "availability_status": "configured"
            if adapter.is_configured()
            else "missing_client_secret",
            "redirect_uri": settings.X_REDIRECT_URI,
            "connected_accounts": [a.model_dump(mode="json") for a in accounts],
        },
        message="X integration status retrieved.",
        request=request,
    )


@router.delete(
    "/connections/{account_id}",
    summary="Disconnect a connected X account",
)
async def disconnect_x_account(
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
    return ok_response(None, message="X account disconnected.", request=request)
