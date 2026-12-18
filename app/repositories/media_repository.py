from collections.abc import Mapping, Sequence
from typing import Any

from bson import ObjectId

from app.core.database import Collections, to_object_id
from app.enums.media import MediaStatus
from app.repositories.base import BaseRepository


class MediaFolderRepository(BaseRepository):
    collection_name = Collections.MEDIA_FOLDERS

    async def list_for_user(self, user_id: ObjectId) -> list[dict[str, Any]]:
        return await self.col.find({"user_id": user_id}).sort("name", 1).to_list(length=200)


class MediaRepository(BaseRepository):
    collection_name = Collections.MEDIA

    async def find_many_owned(
        self, user_id: ObjectId, media_ids: Sequence[str | ObjectId]
    ) -> list[dict[str, Any]]:
        oids = [to_object_id(mid, field_name="media_id") for mid in media_ids]
        return await self.col.find(
            {
                "_id": {"$in": oids},
                "user_id": user_id,
                "status": {"$ne": MediaStatus.DELETED},
            }
        ).to_list(length=len(oids) or 1)

    async def get_user_storage_bytes(self, user_id: ObjectId) -> int:
        pipeline: list[Mapping[str, Any]] = [
            {
                "$match": {
                    "user_id": user_id,
                    "status": {"$nin": [MediaStatus.DELETED, MediaStatus.FAILED]},
                }
            },
            {"$group": {"_id": None, "total_bytes": {"$sum": "$file_size_bytes"}}},
        ]
        cursor = await self.col.aggregate(pipeline)
        result = await cursor.to_list(length=1)
        if not result:
            return 0
        return int(result[0].get("total_bytes", 0))
