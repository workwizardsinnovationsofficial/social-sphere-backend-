from typing import Any

from fastapi import APIRouter, Depends, Request
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.redis import RedisManager
from app.dependencies import get_db, get_redis, require_verified_user
from app.schemas.common import ok_response
from app.services.publish_service import PublishService

router = APIRouter(prefix="/jobs", tags=["Jobs"])


@router.get(
    "/{job_id}",
    summary="Get publishing job status",
    description="Retrieve status and external result metadata for an owned background publishing job.",
)
async def get_job_status(
    job_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PublishService(db, redis_mgr, settings)
    job = await service.get_job(user["_id"], job_id)
    return ok_response(
        job.model_dump(mode="json"), message="Publishing job retrieved.", request=request
    )


@router.get(
    "/{job_id}/attempts",
    summary="List publishing attempts for a job",
    description="Retrieve attempt logs and retry history for an owned publishing job.",
)
async def list_job_attempts(
    job_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = PublishService(db, redis_mgr, settings)
    attempts = await service.list_job_attempts(user["_id"], job_id)
    return ok_response(attempts, message="Publish attempt history retrieved.", request=request)
