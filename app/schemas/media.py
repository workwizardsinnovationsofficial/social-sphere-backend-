from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.enums.media import MediaStatus, MediaType
from app.enums.social import SocialPlatform
from app.schemas.common import ISTResponseModel, StrictRequestSchema


class RequestUploadUrlRequest(StrictRequestSchema):
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(min_length=3, max_length=100)
    file_size_bytes: int = Field(gt=0)
    media_type: MediaType
    folder_id: str | None = Field(default=None, max_length=64)
    multipart: bool = False
    part_count: int = Field(default=1, ge=1, le=100)


class UploadCompletePart(StrictRequestSchema):
    part_number: int = Field(ge=1, le=1000)
    etag: str = Field(min_length=1, max_length=256)


class CompleteUploadRequest(StrictRequestSchema):
    media_id: str = Field(min_length=12, max_length=64)
    upload_id: str | None = Field(default=None, max_length=256)
    parts: list[UploadCompletePart] = Field(default_factory=list)


class CreateMediaFolderRequest(StrictRequestSchema):
    name: str = Field(min_length=1, max_length=80)


class MediaFolderOut(ISTResponseModel):
    id: str
    name: str
    created_at: datetime


class MediaOut(ISTResponseModel):
    id: str
    filename: str
    media_type: MediaType
    mime_type: str
    file_size_bytes: int
    processed_size_bytes: int | None = None
    status: MediaStatus
    width: int | None = None
    height: int | None = None
    aspect_ratio: float | None = None
    duration_seconds: float | None = None
    frame_rate: float | None = None
    container_format: str | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    has_audio: bool | None = None
    bit_rate: int | None = None
    is_original: bool = True
    variant_kind: str = "original"
    source_media_id: str | None = None
    purpose: str | None = None
    target_platform: str | None = None
    target_account_id: str | None = None
    content_type: str | None = None
    transform_spec: dict[str, Any] | None = None
    folder_id: str | None = None
    thumbnail_url: str | None = None
    download_url: str | None = None
    validation_error: str | None = None
    created_at: datetime
    updated_at: datetime


class MediaMetadataOut(ISTResponseModel):
    media_id: str
    media_type: MediaType
    mime_type: str
    file_size_bytes: int
    width: int | None = None
    height: int | None = None
    aspect_ratio: float | None = None
    duration_seconds: float | None = None
    frame_rate: float | None = None
    container_format: str | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    has_audio: bool | None = None
    bit_rate: int | None = None
    ffmpeg_available: bool = False
    instagram_compatibility: dict[str, Any] = Field(default_factory=dict)
    platform_compatibility: dict[str, Any] = Field(default_factory=dict)


class TransformMediaRequest(StrictRequestSchema):
    target_platform: SocialPlatform = SocialPlatform.INSTAGRAM
    target_account_id: str | None = Field(default=None, max_length=64)
    content_type: str | None = Field(default=None, max_length=32)
    post_format: str = Field(default="post", max_length=32)
    aspect_ratio: Literal["original", "1:1", "4:5", "2:3", "16:9", "9:16", "1.91:1"] = "original"
    crop_x: float = Field(default=0.0, ge=0.0, lt=1.0)
    crop_y: float = Field(default=0.0, ge=0.0, lt=1.0)
    crop_width: float = Field(default=1.0, gt=0.0, le=1.0)
    crop_height: float = Field(default=1.0, gt=0.0, le=1.0)
    zoom: float = Field(default=1.0, ge=1.0, le=5.0)
    rotation: Literal[0, 90, 180, 270] = 0
    trim_start_seconds: float | None = Field(default=None, ge=0.0)
    trim_end_seconds: float | None = Field(default=None, gt=0.0)
    preserve_audio: bool = True

    @model_validator(mode="after")
    def _validate_geometry_and_trim(self) -> "TransformMediaRequest":
        if self.crop_x + self.crop_width > 1.001:
            raise ValueError("crop_x + crop_width cannot exceed 1.0.")
        if self.crop_y + self.crop_height > 1.001:
            raise ValueError("crop_y + crop_height cannot exceed 1.0.")
        if (
            self.trim_start_seconds is not None
            and self.trim_end_seconds is not None
            and self.trim_end_seconds <= self.trim_start_seconds
        ):
            raise ValueError("trim_end_seconds must be greater than trim_start_seconds.")
        return self


class ExtractVideoFrameRequest(StrictRequestSchema):
    timestamp_seconds: float = Field(default=0.0, ge=0.0)
    purpose: Literal["reel_cover", "thumbnail"] = "reel_cover"


class MediaProcessingJobOut(ISTResponseModel):
    job_id: str
    status: Literal["pending", "processing", "ready", "failed", "cancelled"]
    source_media_id: str
    processed_media_id: str | None = None
    processed_media: MediaOut | None = None
    transform_spec: dict[str, Any] = Field(default_factory=dict)
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime


class PresignedUploadOut(BaseModel):
    media_id: str
    object_key: str
    upload_mode: str
    upload_url: str | None = None
    multipart_upload_id: str | None = None
    part_urls: list[dict[str, object]] = Field(default_factory=list)
    expires_in_seconds: int
    required_headers: dict[str, str] = Field(default_factory=dict)
