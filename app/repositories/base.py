from typing import Any

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.asynchronous.database import AsyncDatabase

from app.core.database import to_object_id
from app.utils.time import utc_now


class BaseRepository:
    """Reusable async MongoDB repository base with strict ownership helpers."""

    collection_name: str

    def __init__(self, db: AsyncDatabase) -> None:
        self.db = db
        self.col: AsyncCollection = db[self.collection_name]

    async def insert_one(self, doc: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        payload = {**doc}
        payload.setdefault("created_at", now)
        payload.setdefault("updated_at", now)
        res = await self.col.insert_one(payload)
        payload["_id"] = res.inserted_id
        return payload

    async def find_by_id(
        self,
        doc_id: str | ObjectId,
        *,
        projection: dict[str, int] | None = None,
    ) -> dict[str, Any] | None:
        oid = to_object_id(doc_id)
        return await self.col.find_one({"_id": oid}, projection)

    async def find_owned_by_id(
        self,
        doc_id: str | ObjectId,
        user_id: str | ObjectId,
        *,
        projection: dict[str, int] | None = None,
    ) -> dict[str, Any] | None:
        oid = to_object_id(doc_id)
        uid = to_object_id(user_id, field_name="user_id")
        return await self.col.find_one({"_id": oid, "user_id": uid}, projection)

    async def update_owned_by_id(
        self,
        doc_id: str | ObjectId,
        user_id: str | ObjectId,
        updates: dict[str, Any],
    ) -> dict[str, Any] | None:
        oid = to_object_id(doc_id)
        uid = to_object_id(user_id, field_name="user_id")
        set_data = {**updates, "updated_at": utc_now()}
        return await self.col.find_one_and_update(
            {"_id": oid, "user_id": uid},
            {"$set": set_data},
            return_document=ReturnDocument.AFTER,
        )

    async def delete_owned_by_id(
        self,
        doc_id: str | ObjectId,
        user_id: str | ObjectId,
    ) -> bool:
        oid = to_object_id(doc_id)
        uid = to_object_id(user_id, field_name="user_id")
        res = await self.col.delete_one({"_id": oid, "user_id": uid})
        return res.deleted_count == 1

    async def list_paginated(
        self,
        query: dict[str, Any],
        *,
        page: int = 1,
        page_size: int = 20,
        sort: list[tuple[str, int]] | None = None,
        projection: dict[str, int] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        sort_spec = sort or [("created_at", -1)]
        skip = (page - 1) * page_size
        total = await self.col.count_documents(query)
        cursor = self.col.find(query, projection).sort(sort_spec).skip(skip).limit(page_size)
        items = await cursor.to_list(length=page_size)
        return items, total
