import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.exceptions import AppException
from app.dependencies import get_db, require_verified_user
from app.enums.social import SocialPlatform
from app.middleware.rate_limit import rate_limit
from app.schemas.common import ErrorResponse, ok_response
from app.schemas.post import GenerateDescriptionsRequest, StandaloneAIGenerateRequest
from app.services.ai_service import AIService
from app.services.post_service import PostService

router = APIRouter(prefix="/ai", tags=["AI Content Generation"])


@router.get(
    "/status",
    summary="Get AI description generator status",
    description="Returns configured AI provider, active model name, enabled state, and daily generation limits.",
)
async def get_ai_status(
    request: Request,
    _user: dict[str, Any] = Depends(require_verified_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return ok_response(
        {
            "configured": settings.ai_configured,
            "enabled": settings.AI_GENERATION_ENABLED and settings.FEATURE_FLAGS.get("ai_generation", True),
            "provider": settings.AI_PROVIDER,
            "model": settings.active_ai_model,
            "daily_limit": settings.AI_DAILY_GENERATION_LIMIT,
            "supported_modalities": ["text", "image", "video"],
        },
        message="AI service configuration status retrieved.",
        request=request,
    )


async def _resolve_ai_generation_inputs(
    *,
    post_svc: PostService,
    user_id: Any,
    payload: GenerateDescriptionsRequest,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[SocialPlatform]]:
    if payload.target_account_ids:
        media_items, accounts = await asyncio.gather(
            post_svc._validate_owned_media(user_id, payload.media_ids),
            post_svc._validate_owned_accounts(user_id, payload.target_account_ids),
        )
    else:
        media_items = await post_svc._validate_owned_media(user_id, payload.media_ids)
        accounts = []

    ordered_platforms: list[SocialPlatform] = []
    seen_platforms: set[SocialPlatform] = set()
    for plat in payload.platforms:
        if plat not in seen_platforms:
            seen_platforms.add(plat)
            ordered_platforms.append(plat)
    for acc in accounts:
        plat = SocialPlatform(acc["platform"])
        if plat not in seen_platforms:
            seen_platforms.add(plat)
            ordered_platforms.append(plat)

    return media_items, accounts, ordered_platforms


@router.post(
    "/generate-descriptions",
    dependencies=[Depends(rate_limit("ai_generate", limit=20, window_seconds=60))],
    summary="Generate platform-specific AI descriptions via Gemini",
    description=(
        "Reads the user's shared draft text and optional uploaded R2 images/video, then calls the "
        "configured Gemini Interactions API model (`gemini-4-hydrogen`) in a single request to produce "
        "independent, character-limited, structured descriptions for ONLY the selected platforms."
    ),
    responses={
        200: {
            "description": "Structured platform descriptions generated successfully.",
            "content": {
                "application/json": {
                    "example": {
                        "success": True,
                        "message": "AI descriptions generated successfully.",
                        "data": {
                            "provider": "gemini",
                            "model": "gemini-4-hydrogen",
                            "language": "en",
                            "platforms": ["instagram", "linkedin", "x"],
                            "descriptions_by_platform": {
                                "instagram": {
                                    "caption": "Meet our newest workspace companion.",
                                    "hashtags": ["SocialSphere", "Productivity"],
                                    "alt_text": "Minimalist desk setup photo",
                                },
                                "linkedin": {
                                    "description": None,
                                    "caption": "Excited to introduce our newest workflow upgrade for creators.",
                                    "hashtags": ["CreatorEconomy", "Workflow"],
                                },
                                "x": {
                                    "caption": "Meet our newest creator workflow upgrade.",
                                    "hashtags": [],
                                },
                            },
                            "variants_by_account_id": {},
                            "confirmation_required_before_publish": True,
                        },
                    }
                }
            },
        },
        401: {"model": ErrorResponse, "description": "Authentication required."},
        403: {"model": ErrorResponse, "description": "Email verification required."},
        422: {"model": ErrorResponse, "description": "Invalid request payload or limits."},
        429: {"model": ErrorResponse, "description": "Rate limit or daily AI quota exceeded."},
        503: {"model": ErrorResponse, "description": "AI provider unconfigured or temporarily unavailable."},
    },
)
async def generate_descriptions(
    payload: GenerateDescriptionsRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    post_svc = PostService(db, settings)
    media_items, accounts, ordered_platforms = await _resolve_ai_generation_inputs(
        post_svc=post_svc,
        user_id=user["_id"],
        payload=payload,
    )

    ai_svc = AIService(db, settings)
    descriptions_by_platform = await ai_svc.generate_for_platforms(
        user_id=user["_id"],
        platforms=ordered_platforms,
        media_items=media_items,
        description=payload.description,
        preferred_language=payload.preferred_language,
        tone=payload.tone,
        target_audience=payload.target_audience,
        keywords=payload.keywords,
        call_to_action=payload.call_to_action,
        extra_instructions=payload.instructions,
        post_format=payload.post_format,
        platform_formats=payload.platform_formats,
    )
    variants_by_account_id = {
        str(acc["_id"]): dict(descriptions_by_platform[SocialPlatform(acc["platform"]).value])
        for acc in accounts
        if SocialPlatform(acc["platform"]).value in descriptions_by_platform
    }

    return ok_response(
        {
            "provider": settings.AI_PROVIDER,
            "model": settings.active_ai_model,
            "language": payload.preferred_language,
            "platforms": [p.value for p in ordered_platforms],
            "descriptions_by_platform": descriptions_by_platform,
            "variants_by_account_id": variants_by_account_id,
            "confirmation_required_before_publish": True,
        },
        message="AI descriptions generated successfully.",
        request=request,
    )


@router.post(
    "/generate-descriptions/stream",
    dependencies=[Depends(rate_limit("ai_generate", limit=20, window_seconds=60))],
    summary="Stream platform-specific AI descriptions via Server-Sent Events",
    description=(
        "Streams incremental AI caption deltas and completed per-platform payloads over SSE "
        "for fast real-time UI updates."
    ),
)
async def generate_descriptions_stream(
    payload: GenerateDescriptionsRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> StreamingResponse:
    post_svc = PostService(db, settings)
    media_items, accounts, ordered_platforms = await _resolve_ai_generation_inputs(
        post_svc=post_svc,
        user_id=user["_id"],
        payload=payload,
    )

    ai_svc = AIService(db, settings)
    ai_svc._ensure_ai_enabled_and_configured()

    async def _sse_generator() -> AsyncIterator[str]:
        try:
            async for event in ai_svc.stream_for_platforms(
                user_id=user["_id"],
                platforms=ordered_platforms,
                media_items=media_items,
                description=payload.description,
                preferred_language=payload.preferred_language,
                tone=payload.tone,
                target_audience=payload.target_audience,
                keywords=payload.keywords,
                call_to_action=payload.call_to_action,
                extra_instructions=payload.instructions,
                post_format=payload.post_format,
                platform_formats=payload.platform_formats,
            ):
                if await request.is_disconnected():
                    break
                ev_name = event["event"]
                ev_data = event["data"]
                if ev_name == "complete":
                    descriptions_by_platform = ev_data.get("descriptions_by_platform") or {}
                    variants_by_account_id = {
                        str(acc["_id"]): dict(
                            descriptions_by_platform[SocialPlatform(acc["platform"]).value]
                        )
                        for acc in accounts
                        if SocialPlatform(acc["platform"]).value in descriptions_by_platform
                    }
                    ev_data = {
                        "provider": settings.AI_PROVIDER,
                        "model": settings.active_ai_model,
                        "language": payload.preferred_language,
                        "platforms": [p.value for p in ordered_platforms],
                        "descriptions_by_platform": descriptions_by_platform,
                        "variants_by_account_id": variants_by_account_id,
                        "confirmation_required_before_publish": True,
                    }
                yield f"event: {ev_name}\ndata: {json.dumps(ev_data)}\n\n"
        except AppException as exc:
            err_payload = {
                "code": exc.code,
                "message": exc.message,
                "status": exc.status_code,
                "details": exc.details,
            }
            yield f"event: error\ndata: {json.dumps(err_payload)}\n\n"
        except Exception as exc:
            err_payload = {
                "code": "PROVIDER_ERROR",
                "message": "AI streaming generation failed unexpectedly.",
                "status": 502,
                "details": str(exc)[:200],
            }
            yield f"event: error\ndata: {json.dumps(err_payload)}\n\n"

    return StreamingResponse(
        _sse_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post(
    "/generate",
    dependencies=[Depends(rate_limit("ai_generate", limit=20, window_seconds=60))],
    summary="Generate platform-tailored descriptions for target account IDs",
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
        extra_instructions=payload.instructions,
        post_format=payload.post_format,
        platform_formats=payload.platform_formats,
    )
    return ok_response(
        {
            "provider": settings.AI_PROVIDER,
            "model": settings.active_ai_model,
            "variants_by_account_id": generated,
            "confirmation_required_before_publish": True,
        },
        message="AI content generated successfully.",
        request=request,
    )
