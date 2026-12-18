from datetime import datetime, timedelta
from typing import Any

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.database import Collections
from app.core.exceptions import ConflictException, ValidationException, VersionConflictException
from app.core.permissions import assert_resource_owner
from app.enums.post import PostStatus, ScheduledPostStatus
from app.enums.social import ConnectionStatus
from app.repositories.media_repository import MediaRepository
from app.repositories.misc_repository import ActivityLogRepository
from app.repositories.post_repository import PostRepository, PostVariantRepository
from app.repositories.publishing_repository import ScheduledPostRepository
from app.repositories.social_repository import SocialAccountRepository
from app.schemas.publishing import (
    ReschedulePostRequest,
    ScheduledPostOut,
    SchedulePostRequest,
)
from app.services.preview_service import PreviewService
from app.utils.pagination import build_page_meta
from app.utils.time import (
    DEFAULT_TIMEZONE,
    convert_to_utc,
    format_date_display,
    format_datetime_display,
    format_time_display,
    parse_date_filter_to_utc_range,
    utc_now,
)
from app.utils.validators import validate_timezone_name


def _sched_doc_to_out(doc: dict[str, Any]) -> ScheduledPostOut:
    sched_utc = doc["scheduled_at_utc"]
    display_tz = doc.get("user_timezone") or DEFAULT_TIMEZONE
    return ScheduledPostOut(
        id=str(doc["_id"]),
        post_id=str(doc["post_id"]),
        user_id=str(doc["user_id"]),
        scheduled_at_utc=sched_utc,
        scheduled_date_ist=format_date_display(sched_utc),
        scheduled_time_ist=format_time_display(sched_utc),
        scheduled_at_ist=format_datetime_display(sched_utc),
        user_timezone=display_tz,
        status=ScheduledPostStatus(doc["status"]),
        schedule_version=int(doc["schedule_version"]),
        operation_id=doc.get("operation_id"),
        last_error=doc.get("last_error"),
        created_at=doc["created_at"],
        updated_at=doc["updated_at"],
    )


def _to_utc_schedule_time(dt: datetime, tz_name: str = DEFAULT_TIMEZONE) -> datetime:
    valid_tz = validate_timezone_name(tz_name or DEFAULT_TIMEZONE)
    return convert_to_utc(dt, valid_tz)


class SchedulingService:
    """Manages future post scheduling, timezone normalization, rescheduling, and cancellation."""

    def __init__(self, db: AsyncDatabase, settings: Settings | None = None) -> None:
        self.db = db
        self.settings = settings or get_settings()
        self.posts = PostRepository(db)
        self.variants = PostVariantRepository(db)
        self.accounts = SocialAccountRepository(db)
        self.media_repo = MediaRepository(db)
        self.scheduled = ScheduledPostRepository(db)
        self.activity_logs = ActivityLogRepository(db)
        self.preview_service = PreviewService(self.settings)

    async def _validate_destinations_before_schedule(
        self,
        *,
        user_id: ObjectId,
        post_id: ObjectId,
        action_label: str,
    ) -> None:
        variants = [
            v
            for v in await self.variants.list_for_post(user_id, post_id)
            if v.get("enabled", True)
        ]
        if not variants:
            raise ValidationException(
                message=f"Select at least one enabled destination before {action_label}."
            )
        accounts = await self.accounts.find_many_owned(
            user_id, [v["social_account_id"] for v in variants]
        )
        acct_map = {str(a["_id"]): a for a in accounts}
        for a in accounts:
            if a.get("status") != ConnectionStatus.CONNECTED:
                raise ValidationException(
                    message=f"Account '{a.get('display_name')}' must be connected."
                )

        all_media_ids = list({str(mid) for v in variants for mid in v.get("media_ids", [])})
        media_docs = (
            await self.media_repo.find_many_owned(user_id, all_media_ids) if all_media_ids else []
        )
        media_map = {str(m["_id"]): m for m in media_docs}
        for v in variants:
            acct = acct_map.get(str(v["social_account_id"]))
            if not acct:
                raise ValidationException(message="Missing connected social account.")
            v_media = [
                media_map[str(mid)] for mid in v.get("media_ids", []) if str(mid) in media_map
            ]
            is_valid, errs, _ = self.preview_service.validate_variant(
                variant=v, account=acct, media_items=v_media
            )
            if not is_valid:
                raise ValidationException(
                    message=f"Variant validation failed before {action_label}.",
                    details={"platform": v["platform"], "errors": errs},
                )

    async def schedule_post(
        self,
        *,
        user_id: ObjectId,
        post_id: str,
        payload: SchedulePostRequest,
    ) -> ScheduledPostOut:
        if not payload.confirm_schedule:
            raise ValidationException(message="Explicit schedule confirmation is required.")

        sched_utc = _to_utc_schedule_time(payload.scheduled_at, payload.timezone)
        if sched_utc <= utc_now() + timedelta(seconds=10):
            raise ValidationException(message="Scheduled time must be in the future.")

        doc = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Post not found.")
        if int(checked.get("version", 1)) != payload.expected_version:
            raise VersionConflictException()
        if checked["status"] in (
            PostStatus.PUBLISHING,
            PostStatus.PUBLISHED,
            PostStatus.CANCELLED,
        ):
            raise ConflictException(
                message=f"Cannot schedule a post in status '{checked['status']}'."
            )

        existing_active = await self.scheduled.get_active_for_post(user_id, checked["_id"])
        if existing_active is not None:
            raise ConflictException(
                message="Post already has an active schedule. Use reschedule or cancel first."
            )

        await self._validate_destinations_before_schedule(
            user_id=user_id, post_id=checked["_id"], action_label="scheduling"
        )

        latest = await self.scheduled.get_latest_for_post(user_id, checked["_id"])
        next_sched_version = int(latest["schedule_version"]) + 1 if latest else 1
        now = utc_now()

        updated_post = await self.db[Collections.POSTS].find_one_and_update(
            {"_id": checked["_id"], "user_id": user_id, "version": payload.expected_version},
            {
                "$set": {
                    "status": PostStatus.SCHEDULED,
                    "scheduled_at": sched_utc,
                    "confirmed_version": payload.expected_version,
                    "confirmed_at": now,
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if updated_post is None:
            raise VersionConflictException()

        sched_doc = await self.scheduled.insert_one(
            {
                "user_id": user_id,
                "post_id": checked["_id"],
                "media_ids": list(checked.get("media_ids", [])),
                "scheduled_at_utc": sched_utc,
                "user_timezone": payload.timezone,
                "status": ScheduledPostStatus.SCHEDULED,
                "schedule_version": next_sched_version,
                "draft_version": payload.expected_version,
                "operation_id": None,
                "last_error": None,
                "claimed_at": None,
                "triggered_at": None,
            }
        )
        await self.activity_logs.record(
            user_id=user_id,
            action="post.scheduled",
            resource_type="post",
            resource_id=str(checked["_id"]),
            metadata={
                "scheduled_at_utc": sched_utc.isoformat(),
                "scheduled_at_ist": format_datetime_display(sched_utc),
            },
        )
        return _sched_doc_to_out(sched_doc)

    async def reschedule_post(
        self,
        *,
        user_id: ObjectId,
        post_id: str,
        payload: ReschedulePostRequest,
    ) -> ScheduledPostOut:
        sched_utc = _to_utc_schedule_time(payload.scheduled_at, payload.timezone)
        if sched_utc <= utc_now() + timedelta(seconds=10):
            raise ValidationException(message="Rescheduled time must be in the future.")

        doc = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Post not found.")
        if int(checked.get("version", 1)) != payload.expected_version:
            raise VersionConflictException()
        if checked["status"] in (
            PostStatus.PUBLISHING,
            PostStatus.PUBLISHED,
            PostStatus.CANCELLED,
        ):
            raise ConflictException(
                message=f"Cannot reschedule a post in status '{checked['status']}'."
            )

        await self._validate_destinations_before_schedule(
            user_id=user_id, post_id=checked["_id"], action_label="rescheduling"
        )

        await self.scheduled.cancel_active_for_post(user_id, checked["_id"])
        latest = await self.scheduled.get_latest_for_post(user_id, checked["_id"])
        next_sched_version = int(latest["schedule_version"]) + 1 if latest else 1
        now = utc_now()

        await self.db[Collections.POSTS].update_one(
            {"_id": checked["_id"], "user_id": user_id},
            {
                "$set": {
                    "status": PostStatus.SCHEDULED,
                    "scheduled_at": sched_utc,
                    "confirmed_version": payload.expected_version,
                    "confirmed_at": now,
                    "updated_at": now,
                }
            },
        )
        sched_doc = await self.scheduled.insert_one(
            {
                "user_id": user_id,
                "post_id": checked["_id"],
                "media_ids": list(checked.get("media_ids", [])),
                "scheduled_at_utc": sched_utc,
                "user_timezone": payload.timezone,
                "status": ScheduledPostStatus.SCHEDULED,
                "schedule_version": next_sched_version,
                "draft_version": payload.expected_version,
                "operation_id": None,
                "last_error": None,
                "claimed_at": None,
                "triggered_at": None,
            }
        )
        return _sched_doc_to_out(sched_doc)

    async def cancel_schedule(self, user_id: ObjectId, post_id: str) -> None:
        doc = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Post not found.")
        cancelled = await self.scheduled.cancel_active_for_post(user_id, checked["_id"])
        if cancelled is None and checked["status"] != PostStatus.SCHEDULED:
            raise ConflictException(message="Post does not have an active schedule.")
        await self.db[Collections.POSTS].update_one(
            {"_id": checked["_id"], "user_id": user_id},
            {"$set": {"status": PostStatus.DRAFT, "scheduled_at": None, "updated_at": utc_now()}},
        )

    async def list_scheduled(
        self,
        user_id: ObjectId,
        *,
        page: int = 1,
        page_size: int = 20,
        status: ScheduledPostStatus | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {"user_id": user_id}
        if status:
            query["status"] = status.value
        if start_date or end_date:
            date_filter: dict[str, Any] = {}
            try:
                if start_date:
                    date_filter["$gte"] = parse_date_filter_to_utc_range(
                        start_date, tz_name=DEFAULT_TIMEZONE, end_of_day=False
                    )
                if end_date:
                    date_filter["$lte"] = parse_date_filter_to_utc_range(
                        end_date, tz_name=DEFAULT_TIMEZONE, end_of_day=True
                    )
            except ValueError as exc:
                raise ValidationException(message=str(exc)) from exc
            query["scheduled_at_utc"] = date_filter
        docs, total = await self.scheduled.list_paginated(
            query, page=page, page_size=page_size, sort=[("scheduled_at_utc", -1)]
        )
        return {
            "items": [_sched_doc_to_out(d).model_dump(mode="json") for d in docs],
            "display_timezone": DEFAULT_TIMEZONE,
            "pagination": build_page_meta(page=page, page_size=page_size, total=total).model_dump(),
        }
