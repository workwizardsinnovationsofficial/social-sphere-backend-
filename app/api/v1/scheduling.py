from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.dependencies import get_db, require_verified_user
from app.enums.post import ScheduledPostStatus
from app.schemas.common import ok_response
from app.schemas.publishing import ReschedulePostRequest, SchedulePostRequest
from app.services.scheduling_service import SchedulingService

router = APIRouter(prefix="/scheduling", tags=["Scheduling"])


@router.get("")
async def list_scheduled_posts(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status: ScheduledPostStatus | None = Query(default=None),
    start_date: str | None = Query(
        default=None, description="Optional calendar start date in DD/MM/YYYY or YYYY-MM-DD (IST)."
    ),
    end_date: str | None = Query(
        default=None, description="Optional calendar end date in DD/MM/YYYY or YYYY-MM-DD (IST)."
    ),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = SchedulingService(db, settings)
    data = await service.list_scheduled(
        user["_id"],
        page=page,
        page_size=page_size,
        status=status,
        start_date=start_date,
        end_date=end_date,
    )
    return ok_response(data, message="Scheduled posts retrieved.", request=request)


@router.post("/posts/{post_id}")
async def schedule_post_endpoint(
    post_id: str,
    payload: SchedulePostRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = SchedulingService(db, settings)
    result = await service.schedule_post(user_id=user["_id"], post_id=post_id, payload=payload)
    return ok_response(result.model_dump(mode="json"), message="Post scheduled.", request=request)


@router.patch("/posts/{post_id}/reschedule")
async def reschedule_post_endpoint(
    post_id: str,
    payload: ReschedulePostRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = SchedulingService(db, settings)
    result = await service.reschedule_post(user_id=user["_id"], post_id=post_id, payload=payload)
    return ok_response(result.model_dump(mode="json"), message="Post rescheduled.", request=request)


@router.post("/posts/{post_id}/cancel")
async def cancel_schedule_endpoint(
    post_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = SchedulingService(db, settings)
    await service.cancel_schedule(user["_id"], post_id)
    return ok_response(None, message="Scheduled post cancelled.", request=request)
