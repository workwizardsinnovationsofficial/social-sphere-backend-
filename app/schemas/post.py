import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.enums.media import MediaType
from app.enums.post import PostStatus
from app.enums.social import AccountType, SocialPlatform
from app.schemas.common import ISTResponseModel, StrictRequestSchema

InstagramFormat = Literal["post", "reel", "story"]
SharedMainContentType = Literal["text", "post", "reel", "story", "video"]
_IG_USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")


def _clean_optional_numeric_id(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if not text.isdigit():
        raise ValueError("location_id must be a numeric Facebook Place ID.")
    return text


def _clean_collaborators(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("collaborators must be a list of Instagram usernames.")
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in value:
        handle = str(raw).strip().lstrip("@").lower()
        if not handle:
            continue
        if not _IG_USERNAME_RE.match(handle):
            raise ValueError(
                f"Invalid Instagram collaborator username '@{handle}'. Use letters, numbers, dots, or underscores (max 30 chars)."
            )
        if handle not in seen:
            seen.add(handle)
            cleaned.append(handle)
    if len(cleaned) > 3:
        raise ValueError("Instagram allows at most 3 collaborators per post or reel.")
    return cleaned


def _clean_media_alt_texts(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("media_alt_texts must map media_id strings to alt text.")
    cleaned: dict[str, str] = {}
    for mid, text in value.items():
        key = str(mid).strip()
        if not key:
            continue
        val = str(text or "").strip()
        if len(val) > 1000:
            raise ValueError("Instagram alt text cannot exceed 1000 characters per image.")
        if val:
            cleaned[key] = val
    return cleaned


class CreatePostRequest(StrictRequestSchema):
    title: str | None = Field(default=None, max_length=200)
    description: str = Field(default="", max_length=5000)
    media_ids: list[str] = Field(default_factory=list, max_length=10)
    target_account_ids: list[str] = Field(default_factory=list, max_length=25)
    preferred_language: str = Field(default="en", max_length=16)
    tone: str = Field(default="professional", max_length=50)
    target_audience: str | None = Field(default=None, max_length=200)
    keywords: list[str] = Field(default_factory=list, max_length=20)
    call_to_action: str | None = Field(default=None, max_length=200)
    shared_content_type: SharedMainContentType | None = None
    post_format: InstagramFormat = "post"
    first_comment: str | None = Field(default=None, max_length=2200)
    location: str | None = Field(default=None, max_length=200)
    location_id: str | None = Field(default=None, max_length=64)
    share_to_feed: bool = True
    collaborators: list[str] = Field(default_factory=list, max_length=3)
    is_ai_generated: bool = False
    disable_comments: bool = False
    hide_like_and_view_counts: bool = False
    thumb_offset_ms: int | None = Field(default=None, ge=0)
    cover_media_id: str | None = Field(default=None, max_length=64)
    media_alt_texts: dict[str, str] = Field(default_factory=dict)
    media_edits: dict[str, dict[str, Any]] = Field(default_factory=dict)
    platform_configs: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @field_validator("location_id", mode="before")
    @classmethod
    def _validate_location_id(cls, value: Any) -> str | None:
        return _clean_optional_numeric_id(value)

    @field_validator("collaborators", mode="before")
    @classmethod
    def _validate_collaborators(cls, value: Any) -> list[str]:
        return _clean_collaborators(value)

    @field_validator("media_alt_texts", mode="before")
    @classmethod
    def _validate_alt_texts(cls, value: Any) -> dict[str, str]:
        return _clean_media_alt_texts(value)


class UpdatePostRequest(StrictRequestSchema):
    version: int = Field(ge=1)
    title: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=5000)
    media_ids: list[str] | None = Field(default=None, max_length=10)
    target_account_ids: list[str] | None = Field(default=None, max_length=25)
    preferred_language: str | None = Field(default=None, max_length=16)
    tone: str | None = Field(default=None, max_length=50)
    target_audience: str | None = Field(default=None, max_length=200)
    keywords: list[str] | None = Field(default=None, max_length=20)
    call_to_action: str | None = Field(default=None, max_length=200)
    shared_content_type: SharedMainContentType | None = None
    post_format: InstagramFormat | None = None
    first_comment: str | None = Field(default=None, max_length=2200)
    location: str | None = Field(default=None, max_length=200)
    location_id: str | None = Field(default=None, max_length=64)
    share_to_feed: bool | None = None
    collaborators: list[str] | None = Field(default=None, max_length=3)
    is_ai_generated: bool | None = None
    disable_comments: bool | None = None
    hide_like_and_view_counts: bool | None = None
    thumb_offset_ms: int | None = Field(default=None, ge=0)
    cover_media_id: str | None = Field(default=None, max_length=64)
    media_alt_texts: dict[str, str] | None = None
    media_edits: dict[str, dict[str, Any]] | None = None
    platform_configs: dict[str, dict[str, Any]] | None = None

    @field_validator("location_id", mode="before")
    @classmethod
    def _validate_location_id(cls, value: Any) -> str | None:
        return _clean_optional_numeric_id(value)

    @field_validator("collaborators", mode="before")
    @classmethod
    def _validate_collaborators(cls, value: Any) -> list[str] | None:
        return None if value is None else _clean_collaborators(value)

    @field_validator("media_alt_texts", mode="before")
    @classmethod
    def _validate_alt_texts(cls, value: Any) -> dict[str, str] | None:
        return None if value is None else _clean_media_alt_texts(value)


class GenerateAIContentRequest(StrictRequestSchema):
    media_ids: list[str] | None = Field(default=None, max_length=10)
    description: str | None = Field(default=None, max_length=5000)
    target_account_ids: list[str] | None = Field(default=None, max_length=25)
    preferred_language: str | None = Field(default=None, max_length=40)
    tone: str | None = Field(default=None, max_length=50)
    target_audience: str | None = Field(default=None, max_length=200)
    keywords: list[str] | None = Field(default=None, max_length=20)
    call_to_action: str | None = Field(default=None, max_length=200)
    shared_content_type: SharedMainContentType | None = None
    post_format: InstagramFormat | None = None
    content_type: str | None = Field(default=None, max_length=32)
    platform_formats: dict[str, str] | None = None


class RegenerateVariantRequest(StrictRequestSchema):
    social_account_id: str | None = Field(default=None, max_length=64)
    platform: SocialPlatform | None = None
    tone: str | None = Field(default=None, max_length=50)
    preferred_language: str | None = Field(default=None, max_length=40)
    instructions: str | None = Field(default=None, max_length=500)
    post_format: InstagramFormat | None = None
    content_type: str | None = Field(default=None, max_length=32)


class StandaloneAIGenerateRequest(StrictRequestSchema):
    media_ids: list[str] = Field(default_factory=list, max_length=10)
    description: str = Field(default="", max_length=5000)
    target_account_ids: list[str] = Field(min_length=1, max_length=25)
    preferred_language: str = Field(default="en", max_length=40)
    tone: str = Field(default="professional", max_length=50)
    target_audience: str | None = Field(default=None, max_length=200)
    keywords: list[str] = Field(default_factory=list, max_length=20)
    call_to_action: str | None = Field(default=None, max_length=200)
    shared_content_type: SharedMainContentType | None = None
    post_format: InstagramFormat = "post"
    platform_formats: dict[str, str] = Field(default_factory=dict)
    instructions: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _require_description_or_media(self) -> "StandaloneAIGenerateRequest":
        if not self.description.strip() and not self.media_ids:
            raise ValueError("Provide a description or attach at least one media item.")
        return self


class GenerateDescriptionsRequest(StrictRequestSchema):
    platforms: list[SocialPlatform] = Field(default_factory=list, max_length=8)
    target_account_ids: list[str] = Field(default_factory=list, max_length=25)
    media_ids: list[str] = Field(default_factory=list, max_length=10)
    description: str = Field(default="", max_length=5000)
    preferred_language: str = Field(default="en", max_length=40)
    tone: str = Field(default="engaging", max_length=50)
    target_audience: str | None = Field(default=None, max_length=200)
    keywords: list[str] = Field(default_factory=list, max_length=20)
    call_to_action: str | None = Field(default=None, max_length=200)
    shared_content_type: SharedMainContentType | None = None
    post_format: InstagramFormat = "post"
    platform_formats: dict[str, str] = Field(default_factory=dict)
    instructions: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _validate_targets_and_inputs(self) -> "GenerateDescriptionsRequest":
        if not self.platforms and not self.target_account_ids:
            raise ValueError("Select at least one target platform or social account.")
        if not self.description.strip() and not self.media_ids:
            raise ValueError("Provide a description or upload media so AI can generate copy.")
        return self


class UpdateVariantRequest(StrictRequestSchema):
    version: int | None = Field(default=None, ge=1)
    caption: str | None = Field(default=None, max_length=63206)
    title: str | None = Field(default=None, max_length=200)
    hashtags: list[str] | None = Field(default=None, max_length=35)
    tags: list[str] | None = Field(default=None, max_length=50)
    alt_text: str | None = Field(default=None, max_length=1000)
    call_to_action: str | None = Field(default=None, max_length=200)
    privacy_status: Literal["public", "unlisted", "private"] | None = None
    recipient_phone: str | None = Field(default=None, max_length=32)
    template_name: str | None = Field(default=None, max_length=128)
    template_language: str | None = Field(default=None, max_length=16)
    template_components: list[dict[str, Any]] | None = None
    whatsapp_consent_confirmed: bool | None = None
    whatsapp_window_confirmed: bool | None = None
    parse_mode: Literal["HTML", "MarkdownV2", "plain"] | None = None
    post_format: InstagramFormat | None = None
    first_comment: str | None = Field(default=None, max_length=2200)
    location: str | None = Field(default=None, max_length=200)
    location_id: str | None = Field(default=None, max_length=64)
    share_to_feed: bool | None = None
    collaborators: list[str] | None = Field(default=None, max_length=3)
    is_ai_generated: bool | None = None
    disable_comments: bool | None = None
    hide_like_and_view_counts: bool | None = None
    thumb_offset_ms: int | None = Field(default=None, ge=0)
    cover_media_id: str | None = Field(default=None, max_length=64)
    media_alt_texts: dict[str, str] | None = None
    content_type: str | None = Field(default=None, max_length=32)
    link_url: str | None = Field(default=None, max_length=2000)
    board_id: str | None = Field(default=None, max_length=128)
    board_section_id: str | None = Field(default=None, max_length=128)
    category_id: str | None = Field(default=None, max_length=32)
    default_language: str | None = Field(default=None, max_length=16)
    recording_date: str | None = Field(default=None, max_length=32)
    playlist_id: str | None = Field(default=None, max_length=128)
    made_for_kids: bool | None = None
    embeddable: bool | None = None
    public_stats_viewable: bool | None = None
    license: Literal["youtube", "creativeCommon"] | None = None
    visibility: Literal["PUBLIC", "CONNECTIONS"] | None = None
    disable_reshare: bool | None = None
    reply_settings: Literal["everyone", "mentionedUsers", "following", "subscribers", "verified"] | None = None
    platform_settings: dict[str, Any] | None = None
    media_ids: list[str] | None = Field(default=None, max_length=10)
    enabled: bool | None = None

    @field_validator("location_id", mode="before")
    @classmethod
    def _validate_location_id(cls, value: Any) -> str | None:
        return _clean_optional_numeric_id(value)

    @field_validator("collaborators", mode="before")
    @classmethod
    def _validate_collaborators(cls, value: Any) -> list[str] | None:
        return None if value is None else _clean_collaborators(value)

    @field_validator("media_alt_texts", mode="before")
    @classmethod
    def _validate_alt_texts(cls, value: Any) -> dict[str, str] | None:
        return None if value is None else _clean_media_alt_texts(value)


# Structured AI outputs validated via Pydantic
class InstagramAIContent(BaseModel):
    caption: str = Field(max_length=2200)
    hashtags: list[str] = Field(default_factory=list, max_length=30)
    alt_text: str | None = Field(default=None, max_length=1000)


class FacebookAIContent(BaseModel):
    description: str = Field(max_length=63206)
    hashtags: list[str] = Field(default_factory=list, max_length=30)
    call_to_action: str | None = Field(default=None, max_length=200)


class LinkedInAIContent(BaseModel):
    description: str = Field(max_length=3000)
    hashtags: list[str] = Field(default_factory=list, max_length=15)


class XAIContent(BaseModel):
    text: str = Field(max_length=280)


class YouTubeAIContent(BaseModel):
    title: str = Field(max_length=100)
    description: str = Field(max_length=5000)
    tags: list[str] = Field(default_factory=list, max_length=30)
    privacy_status: Literal["public", "unlisted", "private"] = "private"


class WhatsAppAIContent(BaseModel):
    message_text: str = Field(max_length=4096)


class TelegramAIContent(BaseModel):
    message_text: str = Field(max_length=4096)


class PinterestAIContent(BaseModel):
    title: str = Field(max_length=100)
    description: str = Field(max_length=500)
    keywords: list[str] = Field(default_factory=list, max_length=20)


class PostVariantOut(ISTResponseModel):
    id: str
    post_id: str
    social_account_id: str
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
    template_language: str | None = None
    template_components: list[dict[str, Any]] = Field(default_factory=list)
    whatsapp_consent_confirmed: bool = False
    whatsapp_window_confirmed: bool = False
    parse_mode: str | None = None
    post_format: InstagramFormat = "post"
    first_comment: str | None = None
    location: str | None = None
    location_id: str | None = None
    share_to_feed: bool = True
    collaborators: list[str] = Field(default_factory=list)
    is_ai_generated: bool = False
    disable_comments: bool = False
    hide_like_and_view_counts: bool = False
    thumb_offset_ms: int | None = None
    cover_media_id: str | None = None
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
    media_ids: list[str] = Field(default_factory=list)
    enabled: bool = True
    ai_generated: bool = False
    is_valid: bool = False
    validation_errors: list[str] = Field(default_factory=list)
    validation_warnings: list[str] = Field(default_factory=list)
    updated_at: datetime


class MediaPreviewItem(BaseModel):
    id: str
    media_type: MediaType
    mime_type: str
    preview_url: str | None = None
    original_url: str | None = None
    thumbnail_url: str | None = None
    variant_kind: str = "original"
    width: int | None = None
    height: int | None = None
    duration_seconds: float | None = None
    file_size_bytes: int | None = None


class PlatformPreviewOut(BaseModel):
    variant_id: str
    platform: SocialPlatform
    content_type: str | None = None
    connected_account: dict[str, Any]
    profile_image: str | None = None
    username: str
    caption: str
    title: str | None = None
    hashtags: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    alt_text: str | None = None
    call_to_action: str | None = None
    privacy_status: str | None = None
    post_format: InstagramFormat = "post"
    first_comment: str | None = None
    location: str | None = None
    location_id: str | None = None
    share_to_feed: bool = True
    collaborators: list[str] = Field(default_factory=list)
    is_ai_generated: bool = False
    disable_comments: bool = False
    hide_like_and_view_counts: bool = False
    thumb_offset_ms: int | None = None
    cover_media_id: str | None = None
    cover_preview_url: str | None = None
    media_alt_texts: dict[str, str] = Field(default_factory=dict)
    first_comment_supported: bool = False
    location_supported: bool = False
    instagram_capabilities: dict[str, Any] | None = None
    account_capabilities: dict[str, Any] | None = None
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
    media_preview_urls: list[str] = Field(default_factory=list)
    media_type: MediaType | None = None
    media_dimensions: list[dict[str, int | None]] = Field(default_factory=list)
    media_items: list[MediaPreviewItem] = Field(default_factory=list)
    character_count: int
    platform_character_limit: int
    validation_warnings: list[str] = Field(default_factory=list)
    validation_errors: list[str] = Field(default_factory=list)
    publishing_eligible: bool
    unsupported_feature_info: list[str] = Field(default_factory=list)
    manual_share_fallback: dict[str, Any] | None = None
    rendering_disclaimer: str = (
        "Preview is an approximation; final appearance may vary on the destination platform."
    )


class PostOut(ISTResponseModel):
    id: str
    user_id: str
    title: str | None = None
    description: str
    status: PostStatus
    version: int
    confirmed_version: int | None = None
    confirmed_at: datetime | None = None
    media_ids: list[str] = Field(default_factory=list)
    target_account_ids: list[str] = Field(default_factory=list)
    preferred_language: str
    tone: str
    target_audience: str | None = None
    keywords: list[str] = Field(default_factory=list)
    call_to_action: str | None = None
    shared_content_type: SharedMainContentType | None = None
    post_format: InstagramFormat = "post"
    first_comment: str | None = None
    location: str | None = None
    location_id: str | None = None
    share_to_feed: bool = True
    collaborators: list[str] = Field(default_factory=list)
    is_ai_generated: bool = False
    disable_comments: bool = False
    hide_like_and_view_counts: bool = False
    thumb_offset_ms: int | None = None
    cover_media_id: str | None = None
    media_alt_texts: dict[str, str] = Field(default_factory=dict)
    media_edits: dict[str, dict[str, Any]] = Field(default_factory=dict)
    platform_configs: dict[str, dict[str, Any]] = Field(default_factory=dict)
    scheduled_at: datetime | None = None
    published_at: datetime | None = None
    variants: list[PostVariantOut] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
