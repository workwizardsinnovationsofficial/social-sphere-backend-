from datetime import datetime
from typing import Any

from bson import ObjectId
from pydantic import Field

from app.enums.post import PostStatus
from app.enums.social import AccountType, SocialPlatform
from app.models.base import MongoBaseModel


class PostDocument(MongoBaseModel):
    user_id: ObjectId
    title: str | None = None
    description: str = ""
    status: PostStatus = PostStatus.DRAFT
    version: int = 1
    confirmed_version: int | None = None
    confirmed_at: datetime | None = None
    media_ids: list[ObjectId] = Field(default_factory=list)
    target_account_ids: list[ObjectId] = Field(default_factory=list)
    preferred_language: str = "en"
    tone: str = "professional"
    target_audience: str | None = None
    keywords: list[str] = Field(default_factory=list)
    call_to_action: str | None = None
    shared_content_type: str | None = None
    post_format: str = "post"
    first_comment: str | None = None
    location: str | None = None
    location_id: str | None = None
    share_to_feed: bool = True
    collaborators: list[str] = Field(default_factory=list)
    is_ai_generated: bool = False
    disable_comments: bool = False
    hide_like_and_view_counts: bool = False
    thumb_offset_ms: int | None = None
    cover_media_id: ObjectId | None = None
    media_alt_texts: dict[str, str] = Field(default_factory=dict)
    media_edits: dict[str, dict[str, Any]] = Field(default_factory=dict)
    platform_configs: dict[str, dict[str, Any]] = Field(default_factory=dict)
    scheduled_at: datetime | None = None
    published_at: datetime | None = None
    latest_operation_id: str | None = None


class PostVariantDocument(MongoBaseModel):
    user_id: ObjectId
    post_id: ObjectId
    social_account_id: ObjectId
    platform: SocialPlatform
    account_type: AccountType
    content_type: str | None = None
    caption: str = ""
    title: str | None = None
    hashtags: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    alt_text: str | None = None
    call_to_action: str | None = None
    privacy_status: str | None = None
    recipient_phone: str | None = None
    template_name: str | None = None
    post_format: str = "post"
    first_comment: str | None = None
    location: str | None = None
    location_id: str | None = None
    share_to_feed: bool = True
    collaborators: list[str] = Field(default_factory=list)
    is_ai_generated: bool = False
    disable_comments: bool = False
    hide_like_and_view_counts: bool = False
    thumb_offset_ms: int | None = None
    cover_media_id: ObjectId | None = None
    media_alt_texts: dict[str, str] = Field(default_factory=dict)
    link_url: str | None = None
    board_id: str | None = None
    board_section_id: str | None = None
    category_id: str | None = None
    default_language: str | None = None
    recording_date: str | None = None
    playlist_id: str | None = None
    made_for_kids: bool | None = None
    embeddable: bool = True
    public_stats_viewable: bool = True
    license: str | None = None
    visibility: str | None = None
    disable_reshare: bool = False
    reply_settings: str | None = None
    platform_settings: dict[str, Any] = Field(default_factory=dict)
    media_ids: list[ObjectId] = Field(default_factory=list)
    enabled: bool = True
    ai_generated: bool = False
    is_valid: bool = False
    validation_errors: list[str] = Field(default_factory=list)
    validation_warnings: list[str] = Field(default_factory=list)
