from datetime import datetime
from typing import Any

from bson import ObjectId
from pydantic import Field

from app.enums.social import AccountType, ConnectionStatus, SocialPlatform
from app.models.base import MongoBaseModel


class SocialAccountDocument(MongoBaseModel):
    user_id: ObjectId
    platform: SocialPlatform
    account_type: AccountType
    platform_account_id: str
    username: str
    display_name: str
    profile_image_url: str | None = None
    status: ConnectionStatus = ConnectionStatus.CONNECTED
    capabilities: dict[str, Any] = Field(default_factory=dict)
    scopes: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    token_expires_at: datetime | None = None
    last_validated_at: datetime | None = None
    last_error: str | None = None


class OAuthConnectionDocument(MongoBaseModel):
    user_id: ObjectId
    social_account_id: ObjectId
    platform: SocialPlatform
    access_token_encrypted: str
    refresh_token_encrypted: str | None = None
    token_type: str = "Bearer"  # noqa: S105
    scopes: list[str] = Field(default_factory=list)
    token_expires_at: datetime | None = None
    refresh_expires_at: datetime | None = None
    last_refreshed_at: datetime | None = None
    revoked_at: datetime | None = None
