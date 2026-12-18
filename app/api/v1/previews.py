from typing import Any

from fastapi import APIRouter, Depends, Request
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.dependencies import get_db, require_verified_user
from app.schemas.common import ok_response
from app.services.post_service import PostService

router = APIRouter(prefix="/previews", tags=["Previews"])


@router.get("/posts/{post_id}")
async def get_post_previews_alias(
    post_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PostService(db, settings)
    previews = await service.get_previews(user["_id"], post_id)
    return ok_response(
        [p.model_dump(mode="json") for p in previews],
        message="Platform previews generated.",
        request=request,
    )
