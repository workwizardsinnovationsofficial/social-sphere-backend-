from datetime import timedelta
from typing import Any

from bson import ObjectId
from pymongo import ReturnDocument

from app.core.database import Collections, to_object_id
from app.enums.notification import NotificationChannel, NotificationType
from app.repositories.base import BaseRepository
from app.utils.time import utc_now


class NotificationRepository(BaseRepository):
    collection_name = Collections.NOTIFICATIONS

    async def create_notification(
        self,
        *,
        user_id: ObjectId,
        type_: NotificationType,
        title: str,
        message: str,
        channel: NotificationChannel = NotificationChannel.IN_APP,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self.insert_one(
            {
                "user_id": user_id,
                "type": type_,
                "channel": channel,
                "title": title,
                "message": message,
                "is_read": False,
                "read_at": None,
                "metadata": metadata or {},
            }
        )

    async def mark_read(
        self, notification_id: str | ObjectId, user_id: ObjectId
    ) -> dict[str, Any] | None:
        oid = to_object_id(notification_id, field_name="notification_id")
        now = utc_now()
        return await self.col.find_one_and_update(
            {"_id": oid, "user_id": user_id},
            {"$set": {"is_read": True, "read_at": now, "updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )

    async def mark_all_read(self, user_id: ObjectId) -> int:
        now = utc_now()
        res = await self.col.update_many(
            {"user_id": user_id, "is_read": False},
            {"$set": {"is_read": True, "read_at": now, "updated_at": now}},
        )
        return res.modified_count


class AnalyticsRepository(BaseRepository):
    collection_name = Collections.ANALYTICS

    async def upsert_metric(
        self,
        *,
        user_id: ObjectId,
        social_account_id: ObjectId,
        platform: str,
        external_post_id: str,
        post_id: ObjectId | None,
        metrics: dict[str, Any],
    ) -> dict[str, Any]:
        now = utc_now()
        doc = await self.col.find_one_and_update(
            {
                "user_id": user_id,
                "social_account_id": social_account_id,
                "external_post_id": external_post_id,
            },
            {
                "$set": {
                    "platform": platform,
                    "post_id": post_id,
                    **metrics,
                    "synced_at": now,
                    "updated_at": now,
                },
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        assert doc is not None
        return dict(doc)


class AnalyticsSnapshotRepository(BaseRepository):
    collection_name = Collections.ANALYTICS_SNAPSHOTS

    async def get_latest_for_publication(
        self,
        *,
        user_id: ObjectId,
        publication_id: ObjectId,
    ) -> dict[str, Any] | None:
        return await self.col.find_one(
            {"user_id": user_id, "publication_id": publication_id},
            sort=[("collected_at", -1)],
        )

    async def count_for_publication(
        self,
        *,
        user_id: ObjectId,
        publication_id: ObjectId,
    ) -> int:
        return int(
            await self.col.count_documents(
                {"user_id": user_id, "publication_id": publication_id}
            )
        )

    async def maybe_record_snapshot(
        self,
        *,
        user_id: ObjectId,
        publication_id: ObjectId,
        post_id: ObjectId | None,
        social_account_id: ObjectId,
        platform: str,
        external_post_id: str,
        content_type: str,
        post_format: str | None,
        metrics: dict[str, Any],
        metric_availability: dict[str, Any],
        story_status: str | None = None,
        provider_api_version: str = "v22.0",
        data_source: str = "meta_graph_api",
        min_interval_seconds: int = 900,
    ) -> tuple[dict[str, Any], bool]:
        now = utc_now()
        latest = await self.get_latest_for_publication(
            user_id=user_id, publication_id=publication_id
        )
        compare_keys = (
            "views",
            "reach",
            "likes",
            "comments",
            "shares",
            "saves",
            "reposts",
            "total_interactions",
            "profile_visits",
            "follows",
            "replies",
            "exits",
            "taps_forward",
            "taps_back",
            "swipe_forward",
            "avg_watch_time_ms",
            "total_watch_time_ms",
        )
        if latest is not None:
            latest_metrics = latest.get("metrics") or {}
            metrics_changed = any(
                latest_metrics.get(k) != metrics.get(k) for k in compare_keys
            )
            collected_at = latest.get("collected_at")
            elapsed = (
                (now - collected_at).total_seconds()
                if collected_at is not None
                else float(min_interval_seconds + 1)
            )
            if not metrics_changed and elapsed < min_interval_seconds:
                return dict(latest), False

        doc = await self.insert_one(
            {
                "user_id": user_id,
                "publication_id": publication_id,
                "post_id": post_id,
                "social_account_id": social_account_id,
                "platform": platform,
                "external_post_id": external_post_id,
                "content_type": content_type,
                "post_format": post_format,
                "reporting_period": "lifetime",
                "data_source": data_source,
                "provider_api_version": provider_api_version,
                "story_status": story_status,
                "metrics": metrics,
                "metric_availability": metric_availability,
                "collected_at": now,
            }
        )
        return doc, True

    async def list_trends(
        self,
        *,
        user_id: ObjectId,
        publication_id: ObjectId,
        since_dt: Any | None = None,
        until_dt: Any | None = None,
        limit: int = 250,
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {"user_id": user_id, "publication_id": publication_id}
        if since_dt is not None or until_dt is not None:
            time_filter: dict[str, Any] = {}
            if since_dt is not None:
                time_filter["$gte"] = since_dt
            if until_dt is not None:
                time_filter["$lte"] = until_dt
            query["collected_at"] = time_filter
        return (
            await self.col.find(query)
            .sort("collected_at", 1)
            .limit(limit)
            .to_list(length=limit)
        )


class ActivityLogRepository(BaseRepository):
    collection_name = Collections.ACTIVITY_LOGS

    async def record(
        self,
        *,
        user_id: ObjectId,
        action: str,
        resource_type: str,
        resource_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        ip_address: str | None = None,
    ) -> None:
        await self.insert_one(
            {
                "user_id": user_id,
                "action": action,
                "resource_type": resource_type,
                "resource_id": resource_id,
                "metadata": metadata or {},
                "ip_address": ip_address,
            }
        )


class AuditLogRepository(BaseRepository):
    collection_name = Collections.AUDIT_LOGS

    async def record(
        self,
        *,
        actor_id: ObjectId | None,
        actor_role: str | None,
        action: str,
        target_type: str,
        target_id: str | None = None,
        status: str = "success",
        ip_address: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        await self.insert_one(
            {
                "actor_id": actor_id,
                "actor_role": actor_role,
                "action": action,
                "target_type": target_type,
                "target_id": target_id,
                "status": status,
                "ip_address": ip_address,
                "details": details or {},
            }
        )


class WebhookEventRepository(BaseRepository):
    collection_name = Collections.WEBHOOK_EVENTS

    async def record_if_new(
        self,
        *,
        provider: str,
        event_id: str,
        event_type: str,
        payload_summary: dict[str, Any],
        ttl_days: int = 7,
    ) -> bool:
        """Insert webhook event atomically; returns False if duplicate replay detected."""
        now = utc_now()
        try:
            await self.col.insert_one(
                {
                    "provider": provider,
                    "event_id": event_id,
                    "event_type": event_type,
                    "signature_verified": True,
                    "payload_summary": payload_summary,
                    "processed": True,
                    "expires_at": now + timedelta(days=ttl_days),
                    "created_at": now,
                    "updated_at": now,
                }
            )
            return True
        except Exception as exc:
            if "E11000" in str(exc):
                return False
            raise
