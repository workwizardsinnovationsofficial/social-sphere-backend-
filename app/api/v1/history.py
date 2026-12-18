from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.redis import RedisManager
from app.dependencies import get_db, get_redis, require_verified_user
from app.enums.social import SocialPlatform
from app.schemas.analytics import (
    DeletePublicationRequest,
    InstagramCommentModerateRequest,
    InstagramCommentReplyRequest,
)
from app.schemas.common import ok_response
from app.services.analytics_service import InstagramAnalyticsService

router = APIRouter(prefix="/history", tags=["History & Insights"])


@router.get(
    "",
    summary="List account-specific publication history records",
    description=(
        "Return paginated per-account publishing records with media previews, post format, "
        "Instagram eligibility, and cached analytics summaries."
    ),
)
async def list_history(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    platform: SocialPlatform | None = Query(default=None),
    account_id: str | None = Query(default=None, max_length=64),
    content_type: str | None = Query(default=None, max_length=32),
    status: str | None = Query(default=None, max_length=32),
    media_type: str | None = Query(default=None, max_length=16),
    date_range: str | None = Query(default=None, max_length=16),
    search: str | None = Query(default=None, max_length=120),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    svc = InstagramAnalyticsService(db, redis_mgr, settings)
    data = await svc.list_history_publications(
        user["_id"],
        page=page,
        page_size=page_size,
        platform=platform,
        account_id=account_id,
        content_type=content_type,
        status=status,
        media_type=media_type,
        date_range=date_range,
        search=search,
    )
    return ok_response(data, message="Publishing history retrieved.", request=request)


@router.get(
    "/{publication_id}",
    summary="Get account-specific publication record",
    description="Return full metadata, media assets, and status for one account-specific publication.",
)
async def get_publication_detail(
    publication_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    svc = InstagramAnalyticsService(db, redis_mgr, settings)
    out = await svc.get_publication_detail(user["_id"], publication_id)
    return ok_response(
        out.model_dump(mode="json"), message="Publication details retrieved.", request=request
    )


@router.get(
    "/{publication_id}/insights",
    summary="Get full normalized insights for an account-specific publication",
    description=(
        "Return full Meta Graph API v22.0 normalized metrics, breakdowns, Reel watch times, "
        "Story navigation/expiration state, account demographics, and availability metadata."
    ),
)
async def get_publication_insights(
    publication_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    svc = InstagramAnalyticsService(db, redis_mgr, settings)
    out = await svc.get_publication_insights(user["_id"], publication_id)
    return ok_response(
        out.model_dump(mode="json"), message="Publication insights retrieved.", request=request
    )


@router.post(
    "/{publication_id}/insights/refresh",
    summary="Refresh live insights for an account-specific publication",
    description=(
        "Synchronize fresh insights from Meta Graph API with per-publication rate cooldown "
        "while preserving cached/expired Story snapshots when provider metrics expire."
    ),
)
async def refresh_publication_insights(
    publication_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    svc = InstagramAnalyticsService(db, redis_mgr, settings)
    out = await svc.refresh_publication_insights(user["_id"], publication_id)
    return ok_response(
        out.model_dump(mode="json"), message="Publication insights refreshed.", request=request
    )


@router.get(
    "/{publication_id}/insights/trends",
    summary="Get chronological analytics snapshot trends for a publication",
    description="Return stored historical lifetime snapshots in IST across since_publication, 7d, 30d, or custom ranges.",
)
async def get_publication_trends(
    publication_id: str,
    request: Request,
    range: str = Query(default="since_publication", alias="range"),
    start_date: datetime | None = Query(default=None),
    end_date: datetime | None = Query(default=None),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    svc = InstagramAnalyticsService(db, redis_mgr, settings)
    out = await svc.get_publication_trends(
        user["_id"],
        publication_id,
        range_key=range,
        start_date=start_date,
        end_date=end_date,
    )
    return ok_response(
        out.model_dump(mode="json"), message="Publication analytics trends retrieved.", request=request
    )


@router.get(
    "/{publication_id}/comments",
    summary="List real Instagram comments and replies for a publication",
)
async def list_publication_comments(
    publication_id: str,
    request: Request,
    limit: int = Query(default=25, ge=1, le=50),
    after: str | None = Query(default=None),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    svc = InstagramAnalyticsService(db, redis_mgr, settings)
    out = await svc.list_publication_comments(
        user["_id"], publication_id, limit=limit, after=after
    )
    return ok_response(
        out.model_dump(mode="json"), message="Publication comments retrieved.", request=request
    )


@router.post(
    "/{publication_id}/comments/{comment_id}/reply",
    summary="Reply to a live Instagram comment on a publication",
)
async def reply_to_publication_comment(
    publication_id: str,
    comment_id: str,
    payload: InstagramCommentReplyRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    svc = InstagramAnalyticsService(db, redis_mgr, settings)
    res = await svc.reply_to_comment(user["_id"], publication_id, comment_id, payload.message)
    return ok_response(res, message="Comment reply posted.", request=request)


@router.post(
    "/{publication_id}/comments/{comment_id}/moderate",
    summary="Hide, unhide, or delete an Instagram comment (confirmation required for delete)",
)
async def moderate_publication_comment(
    publication_id: str,
    comment_id: str,
    payload: InstagramCommentModerateRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    svc = InstagramAnalyticsService(db, redis_mgr, settings)
    res = await svc.moderate_comment(
        user["_id"],
        publication_id,
        comment_id,
        action=payload.action,
        confirm=payload.confirm,
    )
    return ok_response(res, message="Comment moderation updated.", request=request)


@router.post(
    "/{publication_id}/sync-status",
    summary="Check whether a published destination post still exists on the social platform",
    description=(
        "Verifies live post existence via the official provider API while distinguishing confirmed deletions "
        "from expired tokens, missing permissions, or transient provider errors."
    ),
)
async def sync_publication_status(
    publication_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    svc = InstagramAnalyticsService(db, redis_mgr, settings)
    out = await svc.sync_publication_status(user["_id"], publication_id)
    return ok_response(
        out.model_dump(mode="json"),
        message="Publication existence status checked.",
        request=request,
    )


@router.post(
    "/{publication_id}/delete",
    summary="Delete a published post from social media and/or SocialSphere History",
    description=(
        "Deletes only the selected destination publication. Requires confirm=true. "
        "Mode 'delete_from_social' calls official provider deletion API when supported; "
        "'remove_from_history' hides only the local SocialSphere history record without touching the social platform."
    ),
)
async def delete_publication_post(
    publication_id: str,
    payload: DeletePublicationRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    svc = InstagramAnalyticsService(db, redis_mgr, settings)
    out = await svc.delete_publication(
        user["_id"], publication_id, mode=payload.mode, confirm=payload.confirm
    )
    return ok_response(
        out.model_dump(mode="json"),
        message=out.message,
        request=request,
    )


@router.delete(
    "/{publication_id}",
    summary="Delete a published destination record (provider post and/or local history)",
)
async def delete_publication_delete(
    publication_id: str,
    request: Request,
    mode: str = Query(default="remove_from_history"),
    confirm: bool = Query(default=False),
    payload: DeletePublicationRequest | None = None,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    svc = InstagramAnalyticsService(db, redis_mgr, settings)
    final_mode = payload.mode if payload is not None else mode
    final_confirm = payload.confirm if payload is not None else confirm
    out = await svc.delete_publication(
        user["_id"], publication_id, mode=final_mode, confirm=final_confirm
    )
    return ok_response(
        out.model_dump(mode="json"),
        message=out.message,
        request=request,
    )
