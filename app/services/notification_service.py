from typing import Any

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase

from app.core.exceptions import NotFoundException
from app.enums.notification import NotificationChannel, NotificationType
from app.repositories.misc_repository import NotificationRepository
from app.schemas.notification import NotificationOut
from app.utils.pagination import build_page_meta


def _notif_to_out(doc: dict[str, Any]) -> NotificationOut:
    return NotificationOut(
        id=str(doc["_id"]),
        user_id=str(doc["user_id"]),
        type=NotificationType(doc["type"]),
        channel=NotificationChannel(doc.get("channel", NotificationChannel.IN_APP)),
        title=doc["title"],
        message=doc["message"],
        is_read=bool(doc.get("is_read", False)),
        read_at=doc.get("read_at"),
        metadata=doc.get("metadata", {}),
        created_at=doc["created_at"],
    )


class NotificationService:
    """In-app notifications retrieval and read-state management."""

    def __init__(self, db: AsyncDatabase) -> None:
        self.repo = NotificationRepository(db)

    async def list_notifications(
        self,
        user_id: ObjectId,
        *,
        page: int = 1,
        page_size: int = 20,
        unread_only: bool = False,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {"user_id": user_id}
        if unread_only:
            query["is_read"] = False
        docs, total = await self.repo.list_paginated(query, page=page, page_size=page_size)
        unread_count = await self.repo.col.count_documents({"user_id": user_id, "is_read": False})
        return {
            "items": [_notif_to_out(d).model_dump(mode="json") for d in docs],
            "unread_count": unread_count,
            "pagination": build_page_meta(page=page, page_size=page_size, total=total).model_dump(),
        }

    async def mark_read(self, user_id: ObjectId, notification_id: str) -> NotificationOut:
        updated = await self.repo.mark_read(notification_id, user_id)
        if updated is None:
            raise NotFoundException(message="Notification not found.")
        return _notif_to_out(updated)

    async def mark_all_read(self, user_id: ObjectId) -> int:
        return await self.repo.mark_all_read(user_id)
