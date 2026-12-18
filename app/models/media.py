from datetime import datetime
from typing import Any

from bson import ObjectId
from pydantic import Field

from app.enums.media import MediaStatus, MediaType
from app.models.base import MongoBaseModel


class MediaFolderDocument(MongoBaseModel):
    user_id: ObjectId
    name: str
    name_normalized: str


class MediaDocument(MongoBaseModel):
    user_id: ObjectId
    folder_id: ObjectId | None = None
    filename: str
    object_key: str
    thumbnail_key: str | None = None
    processed_key: str | None = None
    processed_size_bytes: int | None = None
    source_media_id: ObjectId | None = None
    purpose: str | None = None
    target_platform: str | None = None
    target_account_id: ObjectId | None = None
    content_type: str | None = None
    transform_spec: dict[str, Any] | None = None
    media_type: MediaType
    mime_type: str
    file_size_bytes: int
    status: MediaStatus = MediaStatus.PENDING_UPLOAD
    width: int | None = None
    height: int | None = None
    duration_seconds: float | None = None
    checksum_sha256: str | None = None
    multipart_upload_id: str | None = None
    validation_error: str | None = None
    metadata: dict[str, object] = Field(default_factory=dict)


class MediaProcessingJobDocument(MongoBaseModel):
    user_id: ObjectId
    source_media_id: ObjectId
    processed_media_id: ObjectId | None = None
    status: str = "pending"
    transform_spec: dict[str, Any] = Field(default_factory=dict)
    error_message: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
