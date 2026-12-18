from collections.abc import Mapping
from typing import Any

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.database import Collections, serialize_doc
from app.core.permissions import assert_resource_owner
from app.core.redis import RedisManager
from app.enums.post import PostStatus, PublishJobStatus, ScheduledPostStatus
from app.enums.social import ConnectionStatus, SocialPlatform
from app.repositories.misc_repository import AnalyticsRepository
from app.repositories.post_repository import PostRepository
from app.repositories.publishing_repository import PublishJobRepository
from app.repositories.social_repository import SocialAccountRepository
from app.schemas.analytics import (
    DashboardSummaryOut,
    PlatformMetricSummary,
    PostAnalyticsOut,
)
from app.services.analytics_service import InstagramAnalyticsService
from app.services.token_service import TokenService
from app.utils.pagination import build_page_meta
from app.utils.time import (
    DEFAULT_TIMEZONE,
    format_date_display,
    format_datetime_display,
    format_time_display,
    utc_now,
)


class DashboardService:
    """User-isolated dashboard summary and social analytics orchestration."""

    def __init__(
        self,
        db: AsyncDatabase,
        redis_mgr: RedisManager,
        settings: Settings | None = None,
    ) -> None:
        self.db = db
        self.redis_mgr = redis_mgr
        self.settings = settings or get_settings()
        self.posts = PostRepository(db)
        self.accounts = SocialAccountRepository(db)
        self.jobs = PublishJobRepository(db)
        self.analytics = AnalyticsRepository(db)
        self.token_service = TokenService(redis_mgr=redis_mgr, settings=self.settings)

    async def get_dashboard_summary(self, user: dict[str, Any]) -> dict[str, Any]:
        user_id: ObjectId = user["_id"]
        uid_str = str(user_id)

        cached = await self.redis_mgr.get_user_cache(uid_str, "dashboard", "summary")
        if cached is not None:
            return dict(cached)

        total_accounts = await self.db[Collections.SOCIAL_ACCOUNTS].count_documents(
            {"user_id": user_id, "status": {"$ne": ConnectionStatus.DISCONNECTED}}
        )
        total_drafts = await self.db[Collections.POSTS].count_documents(
            {"user_id": user_id, "status": PostStatus.DRAFT}
        )
        total_published = await self.db[Collections.POSTS].count_documents(
            {
                "user_id": user_id,
                "status": {"$in": [PostStatus.PUBLISHED, PostStatus.PARTIALLY_PUBLISHED]},
            }
        )
        total_scheduled = await self.db[Collections.POSTS].count_documents(
            {"user_id": user_id, "status": PostStatus.SCHEDULED}
        )
        total_failed = await self.db[Collections.POSTS].count_documents(
            {"user_id": user_id, "status": PostStatus.FAILED}
        )

        # Platform-wise counts
        pipeline: list[Mapping[str, Any]] = [
            {"$match": {"user_id": user_id}},
            {
                "$group": {
                    "_id": "$platform",
                    "published_count": {
                        "$sum": {"$cond": [{"$eq": ["$status", PublishJobStatus.PUBLISHED]}, 1, 0]}
                    },
                    "failed_count": {
                        "$sum": {
                            "$cond": [
                                {
                                    "$in": [
                                        "$status",
                                        [PublishJobStatus.FAILED, PublishJobStatus.UNKNOWN],
                                    ]
                                },
                                1,
                                0,
                            ]
                        }
                    },
                }
            },
        ]
        agg_cursor = await self.db[Collections.PUBLISH_JOBS].aggregate(pipeline)
        agg = await agg_cursor.to_list(length=20)
        platform_counts = [
            PlatformMetricSummary(
                platform=SocialPlatform(row["_id"]),
                published_count=int(row["published_count"]),
                failed_count=int(row["failed_count"]),
            )
            for row in agg
            if row.get("_id") in {p.value for p in SocialPlatform}
        ]

        acct_docs = (
            await self.db[Collections.SOCIAL_ACCOUNTS]
            .find(
                {"user_id": user_id, "status": {"$ne": ConnectionStatus.DISCONNECTED}},
                {
                    "platform": 1,
                    "account_type": 1,
                    "username": 1,
                    "display_name": 1,
                    "status": 1,
                    "token_expires_at": 1,
                    "last_error": 1,
                },
            )
            .to_list(length=50)
        )

        recent_jobs = (
            await self.db[Collections.PUBLISH_JOBS]
            .find(
                {"user_id": user_id},
                {
                    "post_id": 1,
                    "platform": 1,
                    "status": 1,
                    "external_post_url": 1,
                    "error_message": 1,
                    "created_at": 1,
                },
            )
            .sort("created_at", -1)
            .limit(10)
            .to_list(length=10)
        )

        upcoming = (
            await self.db[Collections.SCHEDULED_POSTS]
            .find({"user_id": user_id, "status": ScheduledPostStatus.SCHEDULED})
            .sort("scheduled_at_utc", 1)
            .limit(10)
            .to_list(length=10)
        )

        notifs = (
            await self.db[Collections.NOTIFICATIONS]
            .find({"user_id": user_id})
            .sort("created_at", -1)
            .limit(10)
            .to_list(length=10)
        )

        now = utc_now()
        summary = DashboardSummaryOut(
            generated_at=now,
            total_connected_accounts=total_accounts,
            total_drafts=total_drafts,
            total_published_posts=total_published,
            total_scheduled_posts=total_scheduled,
            total_failed_posts=total_failed,
            platform_publishing_counts=platform_counts,
            account_health=[serialize_doc(a) for a in acct_docs if a is not None],
            recent_publishing_activity=[serialize_doc(j) for j in recent_jobs if j is not None],
            upcoming_scheduled_posts=[serialize_doc(s) for s in upcoming if s is not None],
            recent_notifications=[serialize_doc(n) for n in notifs if n is not None],
        ).model_dump(mode="json")

        is_verified = bool(user.get("is_verified", False))
        payload = {
            **summary,
            "display_timezone": DEFAULT_TIMEZONE,
            "generated_at_ist": format_datetime_display(now),
            "generated_date_ist": format_date_display(now),
            "generated_time_ist": format_time_display(now),
            "is_verified": is_verified,
            "verification_required": not is_verified,
            "show_verification_popup": not is_verified,
        }
        await self.redis_mgr.set_user_cache(
            uid_str, "dashboard", "summary", payload, ttl_seconds=30
        )
        return payload

    async def list_analytics(
        self,
        user_id: ObjectId,
        *,
        page: int = 1,
        page_size: int = 20,
        platform: SocialPlatform | None = None,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {"user_id": user_id}
        if platform:
            query["platform"] = platform.value
        docs, total = await self.analytics.list_paginated(
            query, page=page, page_size=page_size, sort=[("synced_at", -1)]
        )
        items = [
            PostAnalyticsOut(
                id=str(d["_id"]),
                publication_id=str(d["publication_id"]) if d.get("publication_id") else None,
                social_account_id=str(d["social_account_id"]),
                platform=SocialPlatform(d["platform"]),
                post_id=str(d["post_id"]) if d.get("post_id") else None,
                external_post_id=d["external_post_id"],
                post_format=d.get("post_format"),
                likes=d.get("likes"),
                comments=d.get("comments"),
                shares=d.get("shares"),
                saves=d.get("saves"),
                reposts=d.get("reposts"),
                views=d.get("views"),
                impressions=d.get("impressions"),
                reach=d.get("reach"),
                engagement=d.get("engagement"),
                total_interactions=d.get("total_interactions"),
                profile_visits=d.get("profile_visits"),
                follows=d.get("follows"),
                supported=bool(d.get("supported", True)),
                unsupported_reason=d.get("unsupported_reason"),
                data_freshness=d.get("data_freshness"),
                synced_at=d["synced_at"],
            ).model_dump(mode="json")
            for d in docs
        ]
        return {
            "items": items,
            "pagination": build_page_meta(page=page, page_size=page_size, total=total).model_dump(),
        }

    async def sync_post_analytics(self, user_id: ObjectId, post_id: str) -> list[PostAnalyticsOut]:
        post = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(post, user_id, not_found_message="Post not found.")

        jobs = await self.jobs.col.find(
            {
                "user_id": user_id,
                "post_id": checked["_id"],
                "status": PublishJobStatus.PUBLISHED,
                "external_post_id": {"$ne": None},
            }
        ).to_list(length=50)
        if not jobs:
            return []

        accounts = await self.accounts.find_many_owned(
            user_id, [j["social_account_id"] for j in jobs]
        )
        acct_map = {str(a["_id"]): a for a in accounts}
        ig_svc = InstagramAnalyticsService(self.db, self.redis_mgr, self.settings)

        synced: list[PostAnalyticsOut] = []
        for job in jobs:
            acct = acct_map.get(str(job["social_account_id"]))
            if acct is None:
                continue
            doc, _, _ = await ig_svc.sync_single_publication(
                user_id=user_id,
                job=job,
                account=acct,
                enforce_cooldown=False,
            )
            if doc is None:
                continue
            synced.append(
                PostAnalyticsOut(
                    id=str(doc["_id"]),
                    publication_id=str(doc["publication_id"]) if doc.get("publication_id") else str(job["_id"]),
                    social_account_id=str(doc["social_account_id"]),
                    platform=SocialPlatform(doc["platform"]),
                    post_id=str(doc["post_id"]) if doc.get("post_id") else None,
                    external_post_id=doc["external_post_id"],
                    post_format=doc.get("post_format"),
                    likes=doc.get("likes"),
                    comments=doc.get("comments"),
                    shares=doc.get("shares"),
                    saves=doc.get("saves"),
                    reposts=doc.get("reposts"),
                    views=doc.get("views"),
                    impressions=doc.get("impressions"),
                    reach=doc.get("reach"),
                    engagement=doc.get("engagement"),
                    total_interactions=doc.get("total_interactions"),
                    profile_visits=doc.get("profile_visits"),
                    follows=doc.get("follows"),
                    supported=bool(doc.get("supported", True)),
                    unsupported_reason=doc.get("unsupported_reason"),
                    data_freshness=doc.get("data_freshness"),
                    synced_at=doc["synced_at"],
                )
            )
        return synced
