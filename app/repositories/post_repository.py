from typing import Any

from bson import ObjectId
from pymongo import ReturnDocument

from app.core.database import Collections, to_object_id
from app.repositories.base import BaseRepository
from app.utils.time import utc_now


class PostRepository(BaseRepository):
    collection_name = Collections.POSTS

    async def update_with_version_check(
        self,
        *,
        post_id: ObjectId,
        user_id: ObjectId,
        expected_version: int,
        updates: dict[str, Any],
        invalidate_confirmation: bool = True,
    ) -> dict[str, Any] | None:
        now = utc_now()
        set_data: dict[str, Any] = {**updates, "updated_at": now}
        if invalidate_confirmation:
            set_data["confirmed_version"] = None
            set_data["confirmed_at"] = None

        return await self.col.find_one_and_update(
            {"_id": post_id, "user_id": user_id, "version": expected_version},
            {"$set": set_data, "$inc": {"version": 1}},
            return_document=ReturnDocument.AFTER,
        )

    async def bump_version_and_invalidate_confirmation(
        self, *, post_id: ObjectId, user_id: ObjectId
    ) -> dict[str, Any] | None:
        now = utc_now()
        return await self.col.find_one_and_update(
            {"_id": post_id, "user_id": user_id},
            {
                "$set": {
                    "confirmed_version": None,
                    "confirmed_at": None,
                    "updated_at": now,
                },
                "$inc": {"version": 1},
            },
            return_document=ReturnDocument.AFTER,
        )


class PostVariantRepository(BaseRepository):
    collection_name = Collections.POST_VARIANTS

    async def list_for_post(self, user_id: ObjectId, post_id: ObjectId) -> list[dict[str, Any]]:
        return await self.col.find({"user_id": user_id, "post_id": post_id}).to_list(length=50)

    async def upsert_variant(
        self,
        *,
        user_id: ObjectId,
        post_id: ObjectId,
        social_account_id: ObjectId,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        now = utc_now()
        doc = await self.col.find_one_and_update(
            {"post_id": post_id, "social_account_id": social_account_id},
            {
                "$set": {
                    "user_id": user_id,
                    "post_id": post_id,
                    "social_account_id": social_account_id,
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

    async def delete_for_post(self, user_id: ObjectId, post_id: ObjectId) -> int:
        res = await self.col.delete_many({"user_id": user_id, "post_id": post_id})
        return res.deleted_count

    async def find_owned_variant(
        self, variant_id: str | ObjectId, user_id: ObjectId, post_id: ObjectId
    ) -> dict[str, Any] | None:
        vid = to_object_id(variant_id, field_name="variant_id")
        return await self.col.find_one({"_id": vid, "user_id": user_id, "post_id": post_id})
