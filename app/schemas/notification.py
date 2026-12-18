from datetime import datetime
from typing import Any

from pydantic import Field

from app.enums.notification import NotificationChannel, NotificationType
from app.schemas.common import ISTResponseModel


class NotificationOut(ISTResponseModel):
    id: str
    user_id: str
    type: NotificationType
    channel: NotificationChannel
    title: str
    message: str
    is_read: bool
    read_at: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
