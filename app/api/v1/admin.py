import time
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.database import Collections, serialize_doc, to_object_id
from app.core.exceptions import ConflictException, NotFoundException
from app.core.redis import RedisManager
from app.dependencies import get_db, get_redis, require_admin
from app.enums.post import PublishJobStatus
from app.repositories.misc_repository import AuditLogRepository
from app.repositories.user_repository import UserRepository
from app.schemas.admin import AdminFeatureFlagRequest, AdminSystemHealthOut, AdminUpdateUserRequest
from app.schemas.common import ok_response
from app.utils.pagination import build_page_meta
from app.utils.time import utc_now

router = APIRouter(
    prefix="/admin",
    dependencies=[Depends(require_admin)],
    tags=["Admin"],
)


@router.get("/health")
async def get_admin_health(
    request: Request,
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    t0 = time.perf_counter()
    await db.command("ping")
    mongo_ms = round((time.perf_counter() - t0) * 1000, 2)

    t1 = time.perf_counter()
    await redis_mgr.ping_async()
    redis_ms = round((time.perf_counter() - t1) * 1000, 2)

    redis_client = redis_mgr.get_async_client()
    scheduler_hb = await redis_client.get("worker:scheduler:heartbeat")

    queued_jobs = await db[Collections.PUBLISH_JOBS].count_documents(
        {"status": {"$in": [PublishJobStatus.QUEUED, PublishJobStatus.PROCESSING]}}
    )
    failed_jobs = await db[Collections.PUBLISH_JOBS].count_documents(
        {"status": {"$in": [PublishJobStatus.FAILED, PublishJobStatus.UNKNOWN]}}
    )
    pending_outbox = await db[Collections.JOB_OUTBOX].count_documents({"status": "pending"})

    health = AdminSystemHealthOut(
        status="healthy",
        mongodb={
            "status": "connected",
            "latency_ms": mongo_ms,
            "database": settings.active_database_name,
        },
        redis={"status": "connected", "latency_ms": redis_ms},
        integrations=settings.integration_status,
        queue_stats={
            "active_publish_jobs": queued_jobs,
            "failed_or_unknown_jobs": failed_jobs,
            "pending_outbox_entries": pending_outbox,
        },
        worker_heartbeat={"scheduler_last_seen": scheduler_hb},
        checked_at=utc_now(),
    )
    return ok_response(
        health.model_dump(mode="json"), message="System diagnostics retrieved.", request=request
    )


@router.get("/users")
async def list_users(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: AsyncDatabase = Depends(get_db),
) -> dict[str, Any]:
    repo = UserRepository(db)
    docs, total = await repo.list_paginated(
        {}, page=page, page_size=page_size, projection={"password_hash": 0}
    )
    return ok_response(
        {
            "items": [serialize_doc(d) for d in docs if d is not None],
            "pagination": build_page_meta(page=page, page_size=page_size, total=total).model_dump(),
        },
        message="Users retrieved.",
        request=request,
    )


@router.patch("/users/{user_id}")
async def update_user_admin(
    user_id: str,
    payload: AdminUpdateUserRequest,
    request: Request,
    admin_user: dict[str, Any] = Depends(require_admin),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
) -> dict[str, Any]:
    target_oid = to_object_id(user_id, field_name="user_id")
    if target_oid == admin_user["_id"] and (payload.role or payload.status):
        raise ConflictException(
            message="Administrators cannot modify their own role or status here."
        )

    updates: dict[str, Any] = {}
    if payload.role is not None:
        updates["role"] = payload.role.value
    if payload.status is not None:
        updates["status"] = payload.status.value
    if not updates:
        raise ConflictException(message="No updates provided.")

    updates["updated_at"] = utc_now()
    res = await db[Collections.USERS].update_one({"_id": target_oid}, {"$set": updates})
    if res.matched_count == 0:
        raise NotFoundException(message="User not found.")

    await redis_mgr.invalidate_user_cache(user_id)
    audit = AuditLogRepository(db)
    await audit.record(
        actor_id=admin_user["_id"],
        actor_role=str(admin_user["role"]),
        action="admin.user_updated",
        target_type="user",
        target_id=user_id,
        details=updates,
    )
    updated = await UserRepository(db).find_safe_by_id(target_oid)
    return ok_response(serialize_doc(updated), message="User updated.", request=request)


@router.get("/jobs/failed")
async def list_failed_jobs(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: AsyncDatabase = Depends(get_db),
) -> dict[str, Any]:
    col = db[Collections.PUBLISH_JOBS]
    query = {"status": {"$in": [PublishJobStatus.FAILED, PublishJobStatus.UNKNOWN]}}
    total = await col.count_documents(query)
    docs = (
        await col.find(query)
        .sort("updated_at", -1)
        .skip((page - 1) * page_size)
        .limit(page_size)
        .to_list(length=page_size)
    )
    return ok_response(
        {
            "items": [serialize_doc(d) for d in docs],
            "pagination": build_page_meta(page=page, page_size=page_size, total=total).model_dump(),
        },
        message="Failed and unknown jobs retrieved.",
        request=request,
    )


@router.get("/audit-logs")
async def list_audit_logs(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=30, ge=1, le=100),
    db: AsyncDatabase = Depends(get_db),
) -> dict[str, Any]:
    repo = AuditLogRepository(db)
    docs, total = await repo.list_paginated({}, page=page, page_size=page_size)
    return ok_response(
        {
            "items": [serialize_doc(d) for d in docs if d is not None],
            "pagination": build_page_meta(page=page, page_size=page_size, total=total).model_dump(),
        },
        message="Audit logs retrieved.",
        request=request,
    )


@router.get("/feature-flags")
async def get_feature_flags(
    request: Request,
    settings: Settings = Depends(get_settings),
    redis_mgr: RedisManager = Depends(get_redis),
) -> dict[str, Any]:
    overrides = await redis_mgr.get_async_client().hgetall("config:feature_flags")
    flags: dict[str, bool] = {**settings.FEATURE_FLAGS}
    for k, v in overrides.items():
        flags[str(k)] = str(v).lower() == "true"
    return ok_response(flags, message="Feature flags retrieved.", request=request)


@router.patch("/feature-flags")
async def update_feature_flags(
    payload: AdminFeatureFlagRequest,
    request: Request,
    admin_user: dict[str, Any] = Depends(require_admin),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    client = redis_mgr.get_async_client()
    for k, v in payload.flags.items():
        await client.hset("config:feature_flags", k, "true" if v else "false")
    await AuditLogRepository(db).record(
        actor_id=admin_user["_id"],
        actor_role=str(admin_user["role"]),
        action="admin.feature_flags_updated",
        target_type="feature_flags",
        details=payload.flags,
    )
    overrides = await client.hgetall("config:feature_flags")
    flags: dict[str, bool] = {
        **settings.FEATURE_FLAGS,
        **{str(k): str(v).lower() == "true" for k, v in overrides.items()},
    }
    return ok_response(flags, message="Feature flags updated.", request=request)
