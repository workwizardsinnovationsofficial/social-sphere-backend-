from typing import Any

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.dependencies import get_db, require_verified_user
from app.enums.media import MediaStatus, MediaType
from app.middleware.rate_limit import rate_limit
from app.schemas.common import ok_response
from app.schemas.media import (
    CompleteUploadRequest,
    CreateMediaFolderRequest,
    ExtractVideoFrameRequest,
    RequestUploadUrlRequest,
    TransformMediaRequest,
)
from app.services.media_service import MediaService

router = APIRouter(prefix="/media", tags=["Media"])


@router.post(
    "/upload",
    status_code=201,
    summary="Upload an image or video directly through backend to R2",
    description=(
        "Direct multipart/form-data upload endpoint (images/small videos <= 10 MB; larger videos "
        "should use /media/upload-url for direct-to-R2 multipart upload). Validates magic bytes "
        "and image dimensions before storing."
    ),
    dependencies=[Depends(rate_limit("media_upload", limit=30, window_seconds=60))],
)
async def upload_media_direct(
    request: Request,
    file: UploadFile = File(...),
    media_type: MediaType = Form(...),
    folder_id: str | None = Form(default=None),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    raw_bytes = await file.read()
    service = MediaService(db, settings)
    media = await service.upload_direct(
        user["_id"],
        filename=file.filename or "upload",
        content_type=file.content_type or "application/octet-stream",
        media_type=media_type,
        data=raw_bytes,
        folder_id=folder_id,
    )
    return ok_response(
        media.model_dump(mode="json"),
        message="Media uploaded and verified successfully.",
        request=request,
    )


@router.post(
    "/upload-url",
    dependencies=[Depends(rate_limit("media_upload", limit=30, window_seconds=60))],
)
async def request_upload_url(
    payload: RequestUploadUrlRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = MediaService(db, settings)
    data = await service.initiate_upload(user["_id"], payload)
    return ok_response(
        data.model_dump(mode="json"),
        message="Presigned upload URL generated.",
        request=request,
    )


@router.post("/upload-complete")
async def complete_upload(
    payload: CompleteUploadRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = MediaService(db, settings)
    media = await service.complete_upload(user["_id"], payload)
    return ok_response(
        media.model_dump(mode="json"),
        message="Media upload verified and ready.",
        request=request,
    )


@router.post("/folders", status_code=201)
async def create_folder(
    payload: CreateMediaFolderRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = MediaService(db, settings)
    folder = await service.create_folder(user["_id"], payload)
    return ok_response(
        folder.model_dump(mode="json"),
        message="Media folder created.",
        request=request,
    )


@router.get("/folders")
async def list_folders(
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = MediaService(db, settings)
    folders = await service.list_folders(user["_id"])
    return ok_response(
        [f.model_dump(mode="json") for f in folders],
        message="Media folders retrieved.",
        request=request,
    )


@router.get("")
async def list_media(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    media_type: MediaType | None = Query(default=None),
    folder_id: str | None = Query(default=None),
    search: str | None = Query(default=None),
    status: MediaStatus | None = Query(default=None),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = MediaService(db, settings)
    result = await service.list_media(
        user["_id"],
        page=page,
        page_size=page_size,
        media_type=media_type,
        folder_id=folder_id,
        search=search,
        status=status,
    )
    return ok_response(result, message="Media library retrieved.", request=request)


@router.get("/processing/{job_id}")
async def get_media_processing_job(
    job_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = MediaService(db, settings)
    job = await service.get_processing_job(user["_id"], job_id)
    return ok_response(
        job.model_dump(mode="json"),
        message="Media processing job status retrieved.",
        request=request,
    )


@router.post("/processing/{job_id}/cancel")
async def cancel_media_processing_job(
    job_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = MediaService(db, settings)
    job = await service.cancel_processing_job(user["_id"], job_id)
    return ok_response(
        job.model_dump(mode="json"),
        message="Media processing job cancellation processed.",
        request=request,
    )


@router.get("/{media_id}/metadata")
async def get_media_metadata(
    media_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = MediaService(db, settings)
    meta = await service.get_media_metadata(user["_id"], media_id)
    return ok_response(
        meta.model_dump(mode="json"),
        message="Media metadata retrieved.",
        request=request,
    )


@router.post("/{media_id}/transform")
async def transform_media(
    media_id: str,
    payload: TransformMediaRequest,
    request: Request,
    response: Response,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = MediaService(db, settings)
    job = await service.transform_media(user["_id"], media_id, payload)
    response.status_code = 200 if job.status == "ready" else 202
    return ok_response(
        job.model_dump(mode="json"),
        message="Media transformation completed."
        if job.status == "ready"
        else "Video transformation queued.",
        request=request,
    )


@router.post("/{media_id}/extract-frame", status_code=201)
async def extract_video_frame(
    media_id: str,
    payload: ExtractVideoFrameRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = MediaService(db, settings)
    cover = await service.extract_video_frame(user["_id"], media_id, payload)
    return ok_response(
        cover.model_dump(mode="json"),
        message="Video cover frame extracted.",
        request=request,
    )


@router.get("/{media_id}")
async def get_media(
    media_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = MediaService(db, settings)
    media = await service.get_media(user["_id"], media_id)
    return ok_response(media.model_dump(mode="json"), message="Media retrieved.", request=request)


@router.get("/{media_id}/download-url")
async def get_download_url(
    media_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = MediaService(db, settings)
    data = await service.get_download_url(user["_id"], media_id)
    return ok_response(data, message="Presigned download URL generated.", request=request)


@router.delete("/{media_id}")
async def delete_media(
    media_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = MediaService(db, settings)
    await service.delete_media(user["_id"], media_id)
    return ok_response(None, message="Media deleted.", request=request)
