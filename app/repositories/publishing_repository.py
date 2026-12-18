from datetime import datetime
from typing import Any

from bson import ObjectId
from pymongo import ReturnDocument

from app.core.database import Collections
from app.enums.post import OutboxStatus, PublishJobStatus, ScheduledPostStatus
from app.repositories.base import BaseRepository
from app.utils.time import utc_now


class PublishJobRepository(BaseRepository):
    collection_name = Collections.PUBLISH_JOBS

    async def list_for_post(
        self, user_id: ObjectId, post_id: ObjectId, *, operation_id: str | None = None
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {"user_id": user_id, "post_id": post_id}
        if operation_id:
            query["operation_id"] = operation_id
        return await self.col.find(query).sort("created_at", 1).to_list(length=100)

    async def has_active_jobs_for_media(self, user_id: ObjectId, media_id: ObjectId) -> bool:
        active_statuses = [
            PublishJobStatus.PENDING,
            PublishJobStatus.QUEUED,
            PublishJobStatus.PROCESSING,
            PublishJobStatus.UPLOADING_MEDIA,
            PublishJobStatus.PUBLISHING,
            PublishJobStatus.RETRYING,
        ]
        doc = await self.col.find_one(
            {
                "user_id": user_id,
                "status": {"$in": active_statuses},
                "snapshot.media_ids": str(media_id),
            },
            {"_id": 1},
        )
        return doc is not None

    async def find_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        return await self.col.find_one({"idempotency_key": idempotency_key})

    async def cancel_pending_for_post(self, user_id: ObjectId, post_id: ObjectId) -> int:
        now = utc_now()
        res = await self.col.update_many(
            {
                "user_id": user_id,
                "post_id": post_id,
                "status": {
                    "$in": [
                        PublishJobStatus.PENDING,
                        PublishJobStatus.QUEUED,
                        PublishJobStatus.RETRYING,
                    ]
                },
            },
            {"$set": {"status": PublishJobStatus.CANCELLED, "updated_at": now}},
        )
        return res.modified_count


class PublishAttemptRepository(BaseRepository):
    collection_name = Collections.PUBLISH_ATTEMPTS

    async def list_for_job(self, user_id: ObjectId, job_id: ObjectId) -> list[dict[str, Any]]:
        return (
            await self.col.find({"user_id": user_id, "job_id": job_id})
            .sort("attempt_number", 1)
            .to_list(length=50)
        )


class JobOutboxRepository(BaseRepository):
    collection_name = Collections.JOB_OUTBOX

    async def mark_dispatched(self, outbox_id: ObjectId) -> None:
        now = utc_now()
        await self.col.update_one(
            {"_id": outbox_id},
            {
                "$set": {
                    "status": OutboxStatus.DISPATCHED,
                    "dispatched_at": now,
                    "updated_at": now,
                }
            },
        )

    async def mark_dispatch_failed(
        self, outbox_id: ObjectId, error: str, next_attempt: datetime
    ) -> None:
        now = utc_now()
        await self.col.update_one(
            {"_id": outbox_id},
            {
                "$inc": {"attempts": 1},
                "$set": {
                    "status": OutboxStatus.PENDING,
                    "last_error": error[:500],
                    "next_attempt_at": next_attempt,
                    "updated_at": now,
                },
            },
        )


class ScheduledPostRepository(BaseRepository):
    collection_name = Collections.SCHEDULED_POSTS

    async def get_latest_for_post(
        self, user_id: ObjectId, post_id: ObjectId
    ) -> dict[str, Any] | None:
        return await self.col.find_one(
            {"user_id": user_id, "post_id": post_id},
            sort=[("schedule_version", -1)],
        )

    async def get_active_for_post(
        self, user_id: ObjectId, post_id: ObjectId
    ) -> dict[str, Any] | None:
        return await self.col.find_one(
            {
                "user_id": user_id,
                "post_id": post_id,
                "status": {"$in": [ScheduledPostStatus.SCHEDULED, ScheduledPostStatus.CLAIMING]},
            },
            sort=[("schedule_version", -1)],
        )

    async def cancel_active_for_post(
        self, user_id: ObjectId, post_id: ObjectId
    ) -> dict[str, Any] | None:
        now = utc_now()
        return await self.col.find_one_and_update(
            {
                "user_id": user_id,
                "post_id": post_id,
                "status": ScheduledPostStatus.SCHEDULED,
            },
            {"$set": {"status": ScheduledPostStatus.CANCELLED, "updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )
