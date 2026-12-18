from datetime import datetime
from typing import Any

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase

from app.core.database import Collections, to_object_id
from app.repositories.base import BaseRepository
from app.utils.time import DEFAULT_TIMEZONE, utc_now

PUBLIC_USER_PROJECTION: dict[str, int] = {"password_hash": 0}


class UserRepository(BaseRepository):
    collection_name = Collections.USERS

    async def find_by_email(
        self, email_normalized: str, *, include_password: bool = False
    ) -> dict[str, Any] | None:
        proj = None if include_password else PUBLIC_USER_PROJECTION
        return await self.col.find_one({"email_normalized": email_normalized}, proj)

    async def find_safe_by_id(self, user_id: str | ObjectId) -> dict[str, Any] | None:
        return await self.find_by_id(user_id, projection=PUBLIC_USER_PROJECTION)

    async def mark_verified(self, user_id: ObjectId) -> dict[str, Any] | None:
        now = utc_now()
        return await self.col.find_one_and_update(
            {"_id": user_id},
            {"$set": {"is_verified": True, "verified_at": now, "updated_at": now}},
            projection=PUBLIC_USER_PROJECTION,
            return_document=ReturnDocument.AFTER,
        )

    async def update_password(self, user_id: ObjectId, password_hash: str) -> None:
        now = utc_now()
        await self.col.update_one(
            {"_id": user_id},
            {
                "$set": {
                    "password_hash": password_hash,
                    "password_changed_at": now,
                    "failed_login_attempts": 0,
                    "locked_until": None,
                    "updated_at": now,
                }
            },
        )

    async def set_two_factor_status(
        self,
        user_id: ObjectId,
        *,
        enabled: bool,
        method: str = "email",
    ) -> dict[str, Any] | None:
        now = utc_now()
        updates: dict[str, Any] = {
            "two_factor_enabled": enabled,
            "two_factor_method": method,
            "two_factor_updated_at": now,
            "updated_at": now,
        }
        if enabled:
            updates["two_factor_enabled_at"] = now
        return await self.col.find_one_and_update(
            {"_id": user_id},
            {"$set": updates},
            projection=PUBLIC_USER_PROJECTION,
            return_document=ReturnDocument.AFTER,
        )


class AuthIdentityRepository(BaseRepository):
    collection_name = Collections.AUTH_IDENTITIES

    async def find_by_provider(self, provider: str, provider_user_id: str) -> dict[str, Any] | None:
        return await self.col.find_one({"provider": provider, "provider_user_id": provider_user_id})

    async def list_for_user(self, user_id: ObjectId) -> list[dict[str, Any]]:
        return await self.col.find({"user_id": user_id}).to_list(length=20)


class SessionRepository(BaseRepository):
    collection_name = Collections.SESSIONS

    async def find_by_refresh_hash(self, token_hash: str) -> dict[str, Any] | None:
        return await self.col.find_one({"refresh_token_hash": token_hash})

    async def find_active_by_id(self, session_id: str | ObjectId) -> dict[str, Any] | None:
        oid = to_object_id(session_id, field_name="session_id")
        now = utc_now()
        return await self.col.find_one({"_id": oid, "revoked_at": None, "expires_at": {"$gt": now}})

    async def rotate_refresh_token(
        self,
        *,
        session_id: ObjectId,
        expected_hash: str,
        new_hash: str,
        new_expires_at: datetime,
    ) -> dict[str, Any] | None:
        """Atomically rotate refresh token ONLY if expected_hash still matches (prevents race/reuse)."""
        now = utc_now()
        return await self.col.find_one_and_update(
            {
                "_id": session_id,
                "refresh_token_hash": expected_hash,
                "revoked_at": None,
                "expires_at": {"$gt": now},
            },
            {
                "$set": {
                    "refresh_token_hash": new_hash,
                    "expires_at": new_expires_at,
                    "last_used_at": now,
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )

    async def revoke_session(self, session_id: ObjectId, reason: str = "logout") -> bool:
        now = utc_now()
        res = await self.col.update_one(
            {"_id": session_id, "revoked_at": None},
            {"$set": {"revoked_at": now, "revoked_reason": reason, "updated_at": now}},
        )
        return res.modified_count == 1

    async def revoke_family(self, token_family_id: str, reason: str = "reuse_detected") -> int:
        now = utc_now()
        res = await self.col.update_many(
            {"token_family_id": token_family_id, "revoked_at": None},
            {"$set": {"revoked_at": now, "revoked_reason": reason, "updated_at": now}},
        )
        return res.modified_count

    async def revoke_all_for_user(self, user_id: ObjectId, reason: str = "logout_all") -> int:
        now = utc_now()
        res = await self.col.update_many(
            {"user_id": user_id, "revoked_at": None},
            {"$set": {"revoked_at": now, "revoked_reason": reason, "updated_at": now}},
        )
        return res.modified_count

    async def list_active_for_user(self, user_id: ObjectId) -> list[dict[str, Any]]:
        now = utc_now()
        return (
            await self.col.find(
                {"user_id": user_id, "revoked_at": None, "expires_at": {"$gt": now}},
                {"refresh_token_hash": 0},
            )
            .sort("last_used_at", -1)
            .to_list(length=50)
        )


class TokenVerificationRepository:
    """Shared atomic single-use token store for email verification & password resets."""

    def __init__(self, db: AsyncDatabase, collection_name: str) -> None:
        self.col = db[collection_name]

    async def invalidate_pending_for_user(self, user_id: ObjectId) -> None:
        now = utc_now()
        await self.col.update_many(
            {"user_id": user_id, "consumed_at": None},
            {"$set": {"consumed_at": now, "updated_at": now}},
        )

    async def create_token(
        self,
        *,
        user_id: ObjectId,
        email_normalized: str,
        token_hash: str,
        expires_at: datetime,
    ) -> dict[str, Any]:
        now = utc_now()
        doc = {
            "user_id": user_id,
            "email_normalized": email_normalized,
            "token_hash": token_hash,
            "expires_at": expires_at,
            "consumed_at": None,
            "created_at": now,
            "updated_at": now,
        }
        res = await self.col.insert_one(doc)
        doc["_id"] = res.inserted_id
        return doc

    async def consume_token(self, token_hash: str) -> dict[str, Any] | None:
        """Atomically consume a valid, unexpired, unconsumed token exactly once."""
        now = utc_now()
        return await self.col.find_one_and_update(
            {
                "token_hash": token_hash,
                "consumed_at": None,
                "expires_at": {"$gt": now},
            },
            {"$set": {"consumed_at": now, "updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )

    async def count_created_since(self, user_id: ObjectId, since: datetime) -> int:
        return await self.col.count_documents({"user_id": user_id, "created_at": {"$gte": since}})


class AuthChallengeRepository:
    """Atomic challenge store for OTP verification flows (password reset, 2FA login, 2FA toggle)."""

    def __init__(self, db: AsyncDatabase) -> None:
        self.col = db[Collections.AUTH_CHALLENGES]

    async def invalidate_pending_for_user(self, user_id: ObjectId, purpose: str) -> None:
        now = utc_now()
        await self.col.update_many(
            {
                "user_id": user_id,
                "purpose": purpose,
                "consumed_at": None,
                "invalidated_at": None,
            },
            {"$set": {"invalidated_at": now, "updated_at": now}},
        )

    async def create_challenge(
        self,
        *,
        challenge_id: str,
        user_id: ObjectId,
        email_normalized: str,
        purpose: str,
        otp_digest: str,
        expires_at: datetime,
        cleanup_at: datetime,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        doc = {
            "challenge_id": challenge_id,
            "user_id": user_id,
            "email_normalized": email_normalized,
            "purpose": purpose,
            "otp_digest": otp_digest,
            "created_at": now,
            "updated_at": now,
            "expires_at": expires_at,
            "cleanup_at": cleanup_at,
            "attempt_count": 0,
            "resend_count": 0,
            "last_sent_at": now,
            "consumed_at": None,
            "invalidated_at": None,
            "metadata": metadata or {},
        }
        res = await self.col.insert_one(doc)
        doc["_id"] = res.inserted_id
        return doc

    async def find_by_challenge_id(self, challenge_id: str) -> dict[str, Any] | None:
        return await self.col.find_one({"challenge_id": challenge_id})

    async def delete_by_challenge_id(self, challenge_id: str) -> None:
        await self.col.delete_one({"challenge_id": challenge_id})

    async def consume_if_valid(
        self, *, challenge_id: str, purpose: str, otp_digest: str, max_attempts: int = 5
    ) -> dict[str, Any] | None:
        """Atomically consume challenge only if unexpired, unconsumed, matching purpose & digest."""
        now = utc_now()
        return await self.col.find_one_and_update(
            {
                "challenge_id": challenge_id,
                "purpose": purpose,
                "otp_digest": otp_digest,
                "consumed_at": None,
                "invalidated_at": None,
                "expires_at": {"$gt": now},
                "attempt_count": {"$lt": max_attempts},
            },
            {"$set": {"consumed_at": now, "updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )

    async def increment_attempt(
        self, *, challenge_id: str, purpose: str, max_attempts: int = 5
    ) -> dict[str, Any] | None:
        """Atomically increment attempt_count and invalidate if max_attempts is reached."""
        now = utc_now()
        updated = await self.col.find_one_and_update(
            {
                "challenge_id": challenge_id,
                "purpose": purpose,
                "consumed_at": None,
                "invalidated_at": None,
                "attempt_count": {"$lt": max_attempts},
            },
            {"$inc": {"attempt_count": 1}, "$set": {"updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )
        if updated is not None and int(updated.get("attempt_count", 0)) >= max_attempts:
            await self.col.update_one(
                {"_id": updated["_id"], "invalidated_at": None},
                {"$set": {"invalidated_at": now, "updated_at": now}},
            )
        return updated

    async def update_resent_otp(
        self,
        *,
        challenge_id: str,
        purpose: str,
        new_otp_digest: str,
        new_expires_at: datetime,
        new_cleanup_at: datetime,
        max_resends: int = 5,
    ) -> dict[str, Any] | None:
        now = utc_now()
        return await self.col.find_one_and_update(
            {
                "challenge_id": challenge_id,
                "purpose": purpose,
                "consumed_at": None,
                "invalidated_at": None,
                "resend_count": {"$lt": max_resends},
            },
            {
                "$set": {
                    "otp_digest": new_otp_digest,
                    "expires_at": new_expires_at,
                    "cleanup_at": new_cleanup_at,
                    "last_sent_at": now,
                    "attempt_count": 0,
                    "updated_at": now,
                },
                "$inc": {"resend_count": 1},
            },
            return_document=ReturnDocument.AFTER,
        )

    async def count_created_since(
        self, user_id: ObjectId, since: datetime, *, purpose: str | None = None
    ) -> int:
        query: dict[str, Any] = {"user_id": user_id, "created_at": {"$gte": since}}
        if purpose is not None:
            query["purpose"] = purpose
        return await self.col.count_documents(query)


class UserSettingsRepository(BaseRepository):
    collection_name = Collections.USER_SETTINGS

    async def get_or_create(
        self,
        user_id: ObjectId,
        *,
        default_timezone: str = DEFAULT_TIMEZONE,
        default_language: str = "en",
    ) -> dict[str, Any]:
        existing = await self.col.find_one({"user_id": user_id})
        if existing:
            return dict(existing)
        now = utc_now()
        doc = {
            "user_id": user_id,
            "timezone": default_timezone,
            "language": default_language,
            "default_ai_tone": "professional",
            "email_notifications_enabled": True,
            "publish_failure_alerts": True,
            "token_expiry_alerts": True,
            "scheduled_reminders": True,
            "created_at": now,
            "updated_at": now,
        }
        res = await self.col.insert_one(doc)
        doc["_id"] = res.inserted_id
        return doc

    async def update_for_user(
        self, user_id: ObjectId, updates: dict[str, Any]
    ) -> dict[str, Any] | None:
        now = utc_now()
        return await self.col.find_one_and_update(
            {"user_id": user_id},
            {"$set": {**updates, "updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )


class UsageLimitRepository(BaseRepository):
    collection_name = Collections.USAGE_LIMITS

    async def increment_and_check(
        self,
        *,
        user_id: ObjectId,
        period_key: str,
        metric: str,
        limit: int,
        amount: int = 1,
    ) -> tuple[bool, int]:
        now = utc_now()
        doc = await self.col.find_one_and_update(
            {"user_id": user_id, "period_key": period_key, "metric": metric},
            {
                "$inc": {"count": amount},
                "$set": {"limit": limit, "updated_at": now},
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        assert doc is not None
        current = int(doc["count"])
        if current > limit:
            await self.col.update_one(
                {"_id": doc["_id"]},
                {"$inc": {"count": -amount}},
            )
            return False, current - amount
        return True, current
