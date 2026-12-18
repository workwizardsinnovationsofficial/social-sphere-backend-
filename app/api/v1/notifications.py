from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pymongo.asynchronous.database import AsyncDatabase

from app.dependencies import get_db, require_authenticated_user
from app.schemas.common import ok_response
from app.services.notification_service import NotificationService

router = APIRouter(prefix="/notifications", tags=["Notifications"])


@router.get("")
async def list_notifications(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    unread_only: bool = Query(default=False),
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
) -> dict[str, Any]:
    service = NotificationService(db)
    data = await service.list_notifications(
        user["_id"], page=page, page_size=page_size, unread_only=unread_only
    )
    return ok_response(data, message="Notifications retrieved.", request=request)


@router.patch("/{notification_id}/read")
async def mark_notification_read(
    notification_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
) -> dict[str, Any]:
    service = NotificationService(db)
    notif = await service.mark_read(user["_id"], notification_id)
    return ok_response(
        notif.model_dump(mode="json"), message="Notification marked as read.", request=request
    )


@router.post("/read-all")
async def mark_all_notifications_read(
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
) -> dict[str, Any]:
    service = NotificationService(db)
    count = await service.mark_all_read(user["_id"])
    return ok_response(
        {"marked_read": count}, message="All notifications marked as read.", request=request
    )
