from collections.abc import Sequence
from typing import Any

from bson import ObjectId
from pymongo import ReturnDocument

from app.core.database import Collections, to_object_id
from app.enums.social import ConnectionStatus
from app.repositories.base import BaseRepository
from app.utils.time import utc_now


class SocialAccountRepository(BaseRepository):
    collection_name = Collections.SOCIAL_ACCOUNTS

    async def list_for_user(
        self,
        user_id: ObjectId,
        *,
        platform: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        query: dict[str, Any] = {"user_id": user_id}
        if platform:
            query["platform"] = platform
        if status:
            query["status"] = status
        else:
            query["status"] = {"$ne": ConnectionStatus.DISCONNECTED}
        return await self.col.find(query).sort("created_at", -1).to_list(length=100)

    async def find_many_owned(
        self, user_id: ObjectId, account_ids: Sequence[str | ObjectId]
    ) -> list[dict[str, Any]]:
        oids = [to_object_id(aid, field_name="account_id") for aid in account_ids]
        return await self.col.find(
            {
                "_id": {"$in": oids},
                "user_id": user_id,
                "status": {"$ne": ConnectionStatus.DISCONNECTED},
            }
        ).to_list(length=len(oids) or 1)

    async def upsert_account(
        self,
        *,
        user_id: ObjectId,
        platform: str,
        platform_account_id: str,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        now = utc_now()
        doc = await self.col.find_one_and_update(
            {
                "user_id": user_id,
                "platform": platform,
                "platform_account_id": platform_account_id,
            },
            {
                "$set": {**data, "updated_at": now},
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        assert doc is not None
        return dict(doc)


class OAuthConnectionRepository(BaseRepository):
    collection_name = Collections.OAUTH_CONNECTIONS

    async def upsert_tokens(
        self,
        *,
        user_id: ObjectId,
        social_account_id: ObjectId,
        platform: str,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        now = utc_now()
        doc = await self.col.find_one_and_update(
            {"social_account_id": social_account_id},
            {
                "$set": {
                    "user_id": user_id,
                    "social_account_id": social_account_id,
                    "platform": platform,
                    "revoked_at": None,
                    **data,
                    "updated_at": now,
                },
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        assert doc is not None
        return dict(doc)

    async def find_by_social_account(
        self, user_id: ObjectId, social_account_id: ObjectId
    ) -> dict[str, Any] | None:
        return await self.col.find_one(
            {"user_id": user_id, "social_account_id": social_account_id, "revoked_at": None}
        )

    async def mark_revoked(self, user_id: ObjectId, social_account_id: ObjectId) -> None:
        now = utc_now()
        await self.col.update_one(
            {"user_id": user_id, "social_account_id": social_account_id},
            {"$set": {"revoked_at": now, "updated_at": now}},
        )
