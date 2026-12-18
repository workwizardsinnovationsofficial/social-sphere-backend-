from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.redis import RedisManager
from app.dependencies import get_db, get_redis, require_verified_user
from app.enums.post import PostStatus
from app.middleware.rate_limit import rate_limit
from app.schemas.common import ok_response
from app.schemas.post import (
    CreatePostRequest,
    GenerateAIContentRequest,
    RegenerateVariantRequest,
    UpdatePostRequest,
    UpdateVariantRequest,
)
from app.schemas.publishing import (
    PublishConfirmRequest,
    RetryPublishRequest,
    SchedulePostRequest,
)
from app.services.post_service import PostService
from app.services.publish_service import PublishService
from app.services.scheduling_service import SchedulingService

router = APIRouter(prefix="/posts", tags=["Posts"])


@router.post("", status_code=201)
async def create_post(
    payload: CreatePostRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PostService(db, settings)
    post = await service.create_post(user["_id"], payload)
    return ok_response(post.model_dump(mode="json"), message="Draft created.", request=request)


@router.get("")
async def list_posts(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status: PostStatus | None = Query(default=None),
    search: str | None = Query(default=None),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PostService(db, settings)
    data = await service.list_posts(
        user["_id"], page=page, page_size=page_size, status=status, search=search
    )
    return ok_response(data, message="Posts retrieved.", request=request)


@router.get("/{post_id}")
async def get_post(
    post_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PostService(db, settings)
    post = await service.get_post(user["_id"], post_id)
    return ok_response(post.model_dump(mode="json"), message="Post retrieved.", request=request)


@router.patch("/{post_id}")
async def update_post(
    post_id: str,
    payload: UpdatePostRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PostService(db, settings)
    post = await service.update_post(user["_id"], post_id, payload)
    return ok_response(post.model_dump(mode="json"), message="Post draft updated.", request=request)


@router.delete("/{post_id}")
async def delete_post(
    post_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PostService(db, settings)
    await service.delete_post(user["_id"], post_id)
    return ok_response(None, message="Post deleted.", request=request)


@router.post("/{post_id}/duplicate", status_code=201)
async def duplicate_post(
    post_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PostService(db, settings)
    post = await service.duplicate_post(user["_id"], post_id)
    return ok_response(
        post.model_dump(mode="json"), message="Post duplicated as draft.", request=request
    )


@router.post(
    "/{post_id}/generate",
    dependencies=[Depends(rate_limit("ai_generate_post", limit=20, window_seconds=60))],
)
async def generate_post_content(
    post_id: str,
    request: Request,
    payload: GenerateAIContentRequest | None = None,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PostService(db, settings)
    post = await service.generate_content(user["_id"], post_id, payload)
    return ok_response(
        post.model_dump(mode="json"),
        message="Platform-specific content generated.",
        request=request,
    )


@router.post(
    "/{post_id}/regenerate",
    dependencies=[Depends(rate_limit("ai_regenerate_post", limit=30, window_seconds=60))],
)
async def regenerate_variant(
    post_id: str,
    payload: RegenerateVariantRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PostService(db, settings)
    post = await service.regenerate_variant(user["_id"], post_id, payload)
    return ok_response(
        post.model_dump(mode="json"),
        message="Platform variant regenerated.",
        request=request,
    )


@router.get("/{post_id}/previews")
async def get_previews(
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


@router.patch("/{post_id}/variants/{variant_id}")
async def update_variant(
    post_id: str,
    variant_id: str,
    payload: UpdateVariantRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PostService(db, settings)
    post = await service.update_variant(user["_id"], post_id, variant_id, payload)
    return ok_response(post.model_dump(mode="json"), message="Variant updated.", request=request)


@router.post("/{post_id}/validate")
async def validate_post(
    post_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PostService(db, settings)
    report = await service.validate_post(user["_id"], post_id)
    return ok_response(report, message="Validation completed.", request=request)


@router.post(
    "/{post_id}/publish",
    status_code=202,
    dependencies=[Depends(rate_limit("publish_post", limit=15, window_seconds=60))],
)
async def publish_post(
    post_id: str,
    payload: PublishConfirmRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PublishService(db, redis_mgr, settings)
    status_res = await service.initiate_publish(
        user_id=user["_id"], post_id=post_id, payload=payload
    )
    return ok_response(
        status_res.model_dump(mode="json"),
        message="Publishing jobs queued.",
        request=request,
    )


@router.get("/{post_id}/status")
async def get_publish_status(
    post_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PublishService(db, redis_mgr, settings)
    status_res = await service.get_publish_status(user["_id"], post_id)
    return ok_response(
        status_res.model_dump(mode="json"),
        message="Publishing status retrieved.",
        request=request,
    )


@router.post("/{post_id}/retry", status_code=202)
async def retry_publish(
    post_id: str,
    request: Request,
    payload: RetryPublishRequest | None = None,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PublishService(db, redis_mgr, settings)
    status_res = await service.retry_failed_jobs(
        user_id=user["_id"], post_id=post_id, payload=payload
    )
    return ok_response(
        status_res.model_dump(mode="json"),
        message="Failed publishing jobs re-queued.",
        request=request,
    )


@router.post("/{post_id}/schedule")
async def schedule_post(
    post_id: str,
    payload: SchedulePostRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = SchedulingService(db, settings)
    scheduled = await service.schedule_post(user_id=user["_id"], post_id=post_id, payload=payload)
    return ok_response(
        scheduled.model_dump(mode="json"),
        message="Post scheduled successfully.",
        request=request,
    )


@router.post("/{post_id}/cancel")
async def cancel_post(
    post_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PublishService(db, redis_mgr, settings)
    status_res = await service.cancel_post_publishing(user["_id"], post_id)
    return ok_response(
        status_res.model_dump(mode="json"),
        message="Post publishing/schedule cancelled.",
        request=request,
    )
