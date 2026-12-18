import re
from typing import Any

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase

from app.core.constants import ErrorCode
from app.core.database import Collections, serialize_doc
from app.core.exceptions import UnauthorizedException, ValidationException
from app.core.redis import RedisManager
from app.core.security import verify_password
from app.enums.user import UserStatus
from app.repositories.misc_repository import ActivityLogRepository, AuditLogRepository
from app.repositories.user_repository import (
    SessionRepository,
    UserRepository,
    UserSettingsRepository,
)
from app.schemas.auth import UserPublic
from app.schemas.user import (
    DeleteAccountRequest,
    UpdateProfileRequest,
    UpdateSettingsRequest,
    UserSettingsOut,
)
from app.services.auth_service import _user_doc_to_public
from app.utils.time import (
    DEFAULT_TIMEZONE,
    format_date_display,
    format_datetime_display,
    format_time_display,
    to_ist,
    utc_now,
)
from app.utils.validators import validate_external_url, validate_timezone_name

_HANDLE_RE = re.compile(r"^[a-zA-Z0-9._-]{2,40}$")
_PRESET_RE = re.compile(r"^[a-z0-9-]{2,32}$")


class UserService:
    """User profile, preferences, data export, activity log, and account deletion."""

    def __init__(self, db: AsyncDatabase, redis_mgr: RedisManager) -> None:
        self.db = db
        self.redis_mgr = redis_mgr
        self.users = UserRepository(db)
        self.settings_repo = UserSettingsRepository(db)
        self.sessions = SessionRepository(db)
        self.activity_logs = ActivityLogRepository(db)
        self.audit_logs = AuditLogRepository(db)

    async def update_profile(
        self, user: dict[str, Any], payload: UpdateProfileRequest
    ) -> UserPublic:
        updates: dict[str, Any] = {}
        if payload.name is not None:
            updates["name"] = payload.name.strip()
        if payload.avatar_url is not None:
            if payload.avatar_url == "":
                updates["avatar_url"] = None
            else:
                try:
                    updates["avatar_url"] = validate_external_url(
                        payload.avatar_url, resolve_dns=False
                    )
                except ValueError as exc:
                    raise ValidationException(message=f"Invalid avatar URL: {exc}") from exc

        if payload.avatar_preset is not None:
            cleaned_preset = payload.avatar_preset.strip().lower()
            if not cleaned_preset:
                updates["avatar_preset"] = None
            elif not _PRESET_RE.match(cleaned_preset):
                raise ValidationException(message="Invalid avatar preset identifier.")
            else:
                updates["avatar_preset"] = cleaned_preset

        if payload.cover_theme is not None:
            cleaned_cover = payload.cover_theme.strip().lower()
            if not cleaned_cover:
                updates["cover_theme"] = None
            elif not _PRESET_RE.match(cleaned_cover):
                raise ValidationException(message="Invalid cover theme identifier.")
            else:
                updates["cover_theme"] = cleaned_cover

        if payload.handle is not None:
            cleaned_handle = payload.handle.strip().lstrip("@").lower()
            if not cleaned_handle:
                updates["handle"] = None
            elif not _HANDLE_RE.match(cleaned_handle):
                raise ValidationException(
                    message="Handle must be 2-40 characters using letters, numbers, '.', '_' or '-'."
                )
            else:
                updates["handle"] = cleaned_handle

        if payload.website is not None:
            cleaned_site = payload.website.strip()
            if not cleaned_site:
                updates["website"] = None
            else:
                if not cleaned_site.lower().startswith(("http://", "https://")):
                    cleaned_site = f"https://{cleaned_site}"
                try:
                    updates["website"] = validate_external_url(
                        cleaned_site,
                        allowed_schemes=("https", "http"),
                        resolve_dns=False,
                    )
                except ValueError as exc:
                    raise ValidationException(message=f"Please enter a valid website URL: {exc}") from exc

        for field_name in ("brand_name", "industry", "country", "city", "brand_description", "phone"):
            raw_val = getattr(payload, field_name)
            if raw_val is not None:
                cleaned = raw_val.strip()
                updates[field_name] = cleaned or None

        if not updates:
            return _user_doc_to_public(user)

        now = utc_now()
        updates["updated_at"] = now
        await self.db[Collections.USERS].update_one({"_id": user["_id"]}, {"$set": updates})
        updated = await self.users.find_safe_by_id(user["_id"])
        assert updated is not None
        await self.redis_mgr.invalidate_user_cache(str(user["_id"]))
        await self.activity_logs.record(
            user_id=user["_id"],
            action="user.profile_updated",
            resource_type="user",
            resource_id=str(user["_id"]),
            metadata={"fields": sorted(k for k in updates if k != "updated_at")},
        )
        return _user_doc_to_public(updated)

    async def get_settings(self, user: dict[str, Any]) -> UserSettingsOut:
        doc = await self.settings_repo.get_or_create(
            user["_id"],
            default_timezone=user.get("timezone") or DEFAULT_TIMEZONE,
            default_language=user.get("language", "en"),
        )
        return UserSettingsOut(
            user_id=str(doc["user_id"]),
            timezone=doc["timezone"],
            language=doc["language"],
            default_ai_tone=doc["default_ai_tone"],
            email_notifications_enabled=bool(doc["email_notifications_enabled"]),
            publish_failure_alerts=bool(doc["publish_failure_alerts"]),
            token_expiry_alerts=bool(doc["token_expiry_alerts"]),
            scheduled_reminders=bool(doc["scheduled_reminders"]),
            updated_at=doc["updated_at"],
        )

    async def update_settings(
        self, user: dict[str, Any], payload: UpdateSettingsRequest
    ) -> UserSettingsOut:
        await self.settings_repo.get_or_create(user["_id"])
        updates: dict[str, Any] = {}
        if payload.timezone is not None:
            updates["timezone"] = validate_timezone_name(payload.timezone)
        if payload.language is not None:
            updates["language"] = payload.language.strip()
        if payload.default_ai_tone is not None:
            updates["default_ai_tone"] = payload.default_ai_tone.strip()
        for field in (
            "email_notifications_enabled",
            "publish_failure_alerts",
            "token_expiry_alerts",
            "scheduled_reminders",
        ):
            val = getattr(payload, field)
            if val is not None:
                updates[field] = val

        if updates:
            await self.settings_repo.update_for_user(user["_id"], updates)
            user_sync = {}
            if "timezone" in updates:
                user_sync["timezone"] = updates["timezone"]
            if "language" in updates:
                user_sync["language"] = updates["language"]
            if user_sync:
                user_sync["updated_at"] = utc_now()
                await self.db[Collections.USERS].update_one(
                    {"_id": user["_id"]}, {"$set": user_sync}
                )
        return await self.get_settings(user)

    async def list_activity_logs(
        self, user_id: ObjectId, *, page: int = 1, page_size: int = 20
    ) -> tuple[list[dict[str, Any]], int]:
        docs, total = await self.activity_logs.list_paginated(
            {"user_id": user_id}, page=page, page_size=page_size
        )
        return [serialize_doc(doc) for doc in docs if doc is not None], total

    async def export_user_data(self, user: dict[str, Any]) -> dict[str, Any]:
        uid = user["_id"]
        settings_doc = await self.settings_repo.get_or_create(uid)
        accounts = await self.db[Collections.SOCIAL_ACCOUNTS].find({"user_id": uid}).to_list(100)
        posts = await self.db[Collections.POSTS].find({"user_id": uid}).to_list(500)
        media = await self.db[Collections.MEDIA].find({"user_id": uid}).to_list(500)
        notifications = await self.db[Collections.NOTIFICATIONS].find({"user_id": uid}).to_list(200)

        now = utc_now()
        return {
            "display_timezone": DEFAULT_TIMEZONE,
            "exported_at": to_ist(now).isoformat(),
            "exported_date_ist": format_date_display(now),
            "exported_time_ist": format_time_display(now),
            "exported_at_ist": format_datetime_display(now),
            "user": serialize_doc(user),
            "settings": serialize_doc(settings_doc),
            "social_accounts": [serialize_doc(a) for a in accounts],
            "posts": [serialize_doc(p) for p in posts],
            "media": [serialize_doc(m) for m in media],
            "notifications": [serialize_doc(n) for n in notifications],
        }

    async def delete_account(self, user: dict[str, Any], payload: DeleteAccountRequest) -> None:
        user_with_pw = await self.users.find_by_id(user["_id"])
        if user_with_pw and user_with_pw.get("password_hash"):
            if not payload.password or not verify_password(
                payload.password, user_with_pw["password_hash"]
            ):
                raise UnauthorizedException(
                    message="Password confirmation failed.",
                    code=ErrorCode.INVALID_CREDENTIALS,
                )

        uid = user["_id"]
        now = utc_now()
        await self.sessions.revoke_all_for_user(uid, reason="account_deleted")
        await self.db[Collections.OAUTH_CONNECTIONS].update_many(
            {"user_id": uid},
            {"$set": {"revoked_at": now, "updated_at": now}},
        )
        await self.db[Collections.SOCIAL_ACCOUNTS].update_many(
            {"user_id": uid},
            {"$set": {"status": "disconnected", "updated_at": now}},
        )
        await self.db[Collections.SCHEDULED_POSTS].update_many(
            {"user_id": uid, "status": "scheduled"},
            {"$set": {"status": "cancelled", "updated_at": now}},
        )
        await self.db[Collections.USERS].update_one(
            {"_id": uid},
            {
                "$set": {
                    "status": UserStatus.DELETED,
                    "email_normalized": f"deleted_{uid}_{user['email_normalized']}",
                    "password_hash": None,
                    "updated_at": now,
                }
            },
        )
        await self.redis_mgr.invalidate_user_cache(str(uid))
        await self.audit_logs.record(
            actor_id=uid,
            actor_role=str(user.get("role")),
            action="user.account_deleted",
            target_type="user",
            target_id=str(uid),
        )
