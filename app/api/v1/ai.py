from typing import Any

from fastapi import APIRouter, Depends, Request
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.dependencies import get_db, require_verified_user
from app.middleware.rate_limit import rate_limit
from app.schemas.common import ok_response
from app.schemas.post import StandaloneAIGenerateRequest
from app.services.ai_service import AIService
from app.services.post_service import PostService

router = APIRouter(prefix="/ai", tags=["AI Content Generation"])


@router.get("/status")
async def get_ai_status(
    request: Request,
    _user: dict[str, Any] = Depends(require_verified_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return ok_response(
        {
            "configured": settings.ai_configured,
            "provider": settings.AI_PROVIDER,
            "model": settings.AI_MODEL,
            "daily_limit": settings.AI_DAILY_GENERATION_LIMIT,
        },
        message="AI service configuration status retrieved.",
        request=request,
    )


@router.post(
    "/generate",
    dependencies=[Depends(rate_limit("ai_generate", limit=20, window_seconds=60))],
)
async def generate_standalone_content(
    payload: StandaloneAIGenerateRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    post_svc = PostService(db, settings)
    media_items = await post_svc._validate_owned_media(user["_id"], payload.media_ids)
    accounts = await post_svc._validate_owned_accounts(user["_id"], payload.target_account_ids)

    ai_svc = AIService(db, settings)
    generated = await ai_svc.generate_for_accounts(
        user_id=user["_id"],
        accounts=accounts,
        media_items=media_items,
        description=payload.description,
        preferred_language=payload.preferred_language,
        tone=payload.tone,
        target_audience=payload.target_audience,
        keywords=payload.keywords,
        call_to_action=payload.call_to_action,
        post_format=payload.post_format,
    )
    return ok_response(
        {"variants_by_account_id": generated, "confirmation_required_before_publish": True},
        message="AI content generated successfully.",
        request=request,
    )
