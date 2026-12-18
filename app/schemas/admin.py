from datetime import datetime
from typing import Any

from pydantic import Field

from app.enums.user import UserRole, UserStatus
from app.schemas.common import ISTResponseModel, StrictRequestSchema


class AdminUpdateUserRequest(StrictRequestSchema):
    role: UserRole | None = None
    status: UserStatus | None = None


class AdminFeatureFlagRequest(StrictRequestSchema):
    flags: dict[str, bool] = Field(min_length=1)


class AdminSystemHealthOut(ISTResponseModel):
    status: str
    mongodb: dict[str, Any]
    redis: dict[str, Any]
    integrations: dict[str, bool]
    queue_stats: dict[str, Any]
    worker_heartbeat: dict[str, Any]
    checked_at: datetime
