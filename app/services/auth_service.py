import asyncio
import json
import re
import secrets
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
from bson import ObjectId
from google.auth import exceptions as google_auth_exceptions
from google.auth.transport import requests as google_auth_requests
from google.oauth2 import id_token as google_id_token
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError, PyMongoError
from redis.exceptions import RedisError

from app.core.config import (
    Settings,
    get_settings,
    is_https_request,
    is_placeholder_value,
    validate_redirect_uri,
)
from app.core.constants import ErrorCode
from app.core.database import Collections, to_object_id
from app.core.exceptions import (
    ConflictException,
    ExternalProviderException,
    NotFoundException,
    RateLimitException,
    UnauthorizedException,
    ValidationException,
)
from app.core.logging import get_logger
from app.core.redis import RedisManager
from app.core.security import (
    compute_otp_digest,
    create_access_token,
    generate_csrf_token,
    generate_numeric_otp,
    generate_opaque_token,
    generate_pkce_pair,
    hash_password,
    hash_token,
    validate_password_strength,
    validate_signup_password,
    verify_otp_digest,
    verify_password,
)
from app.enums.user import AuthProvider, UserRole, UserStatus
from app.repositories.misc_repository import ActivityLogRepository, AuditLogRepository
from app.repositories.user_repository import (
    AuthChallengeRepository,
    AuthIdentityRepository,
    SessionRepository,
    TokenVerificationRepository,
    UserRepository,
    UserSettingsRepository,
)
from app.schemas.auth import (
    AuthSessionResult,
    ChangePasswordRequest,
    LoginRequest,
    OtpChallengeOut,
    RegisterRequest,
    SessionInfo,
    TwoFactorActionRequest,
    TwoFactorStatusOut,
    UserPublic,
)
from app.services.email_service import EmailService
from app.utils.time import (
    DEFAULT_TIMEZONE,
    ensure_utc,
    format_date_display,
    format_datetime_display,
    format_time_display,
    utc_after,
    utc_now,
)
from app.utils.validators import mask_email, normalize_email, validate_timezone_name

logger = get_logger(__name__)


class OtpPurpose:
    PASSWORD_RESET = "password_reset"  # noqa: S105
    LOGIN_2FA = "login_2fa"
    ENABLE_2FA = "enable_2fa"
    DISABLE_2FA = "disable_2fa"

_CONSUME_REDIS_KEY_LUA = """
local val = redis.call("get", KEYS[1])
if val then
    redis.call("del", KEYS[1])
end
return val
"""

_SAFE_ERR_CODE_RE = re.compile(r"[^a-zA-Z0-9_.-]")


def _sanitize_oauth_error_code(raw_error: str | None) -> str:
    if not raw_error:
        return "unknown_error"
    cleaned = _SAFE_ERR_CODE_RE.sub("", raw_error.strip())
    return cleaned[:64] or "unknown_error"


def _map_oauth_token_error(
    provider: AuthProvider,
    status_code: int,
    raw_error: str | None,
    raw_description: str | None = None,
) -> tuple[str, int, dict[str, Any]]:
    """Map provider OAuth token-exchange errors to sanitized messages without leaking secrets."""
    err_code = _sanitize_oauth_error_code(raw_error).lower()
    desc_lower = (raw_description or "").lower()
    pname = provider.value.title()

    if err_code == "invalid_client":
        msg = (
            f"{pname} OAuth client authentication failed (invalid_client). "
            "Verify the configured Client ID and Client Secret."
        )
        http_status = 502
    elif err_code == "redirect_uri_mismatch":
        msg = (
            "Google rejected the OAuth redirect_uri (redirect_uri_mismatch). "
            "Verify GOOGLE_REDIRECT_URI exactly matches Google Cloud Console."
            if provider == AuthProvider.GOOGLE
            else f"{pname} rejected the OAuth redirect_uri (redirect_uri_mismatch)."
        )
        http_status = 400
    elif err_code == "invalid_grant":
        if "code verifier" in desc_lower or "pkce" in desc_lower:
            msg = f"{pname} PKCE code_verifier validation failed (invalid_grant)."
        else:
            msg = (
                f"{pname} authorization code is invalid, expired, or already used (invalid_grant). "
                "Start a fresh login request."
            )
        http_status = 401
    elif err_code == "invalid_request":
        msg = (
            f"{pname} rejected the OAuth token request (invalid_request). "
            "Verify request parameters and redirect URI."
        )
        http_status = 400
    elif err_code == "access_denied":
        msg = f"Access was denied by {pname} (access_denied)."
        http_status = 401
    elif err_code in ("unauthorized_client", "disabled_client"):
        msg = f"{pname} OAuth client is unauthorized or disabled ({err_code})."
        http_status = 502
    else:
        msg = f"OAuth token exchange failed for {provider.value}."
        http_status = 502

    details: dict[str, Any] = {"provider_status": status_code}
    if err_code != "unknown_error":
        details["provider_error"] = err_code
    return msg, http_status, details


def _user_doc_to_public(user: dict[str, Any]) -> UserPublic:
    return UserPublic(
        id=str(user["_id"]),
        name=user["name"],
        email=user["email"],
        role=UserRole(user["role"]),
        status=UserStatus(user["status"]),
        is_verified=bool(user.get("is_verified", False)),
        verified_at=user.get("verified_at"),
        last_login_at=user.get("last_login_at"),
        avatar_url=user.get("avatar_url"),
        avatar_preset=user.get("avatar_preset"),
        cover_theme=user.get("cover_theme"),
        handle=user.get("handle"),
        brand_name=user.get("brand_name"),
        industry=user.get("industry"),
        country=user.get("country"),
        city=user.get("city"),
        website=user.get("website"),
        brand_description=user.get("brand_description"),
        phone=user.get("phone"),
        timezone=user.get("timezone") or DEFAULT_TIMEZONE,
        language=user.get("language", "en"),
        two_factor_enabled=bool(user.get("two_factor_enabled", False)),
        two_factor_method=str(user.get("two_factor_method") or "email"),
        two_factor_enabled_at=user.get("two_factor_enabled_at"),
        two_factor_updated_at=user.get("two_factor_updated_at"),
        password_changed_at=user.get("password_changed_at"),
        created_at=user["created_at"],
        updated_at=user["updated_at"],
    )


class AuthService:
    """Authentication, session rotation, email verification, password reset, and social login."""

    def __init__(
        self,
        db: AsyncDatabase,
        redis_mgr: RedisManager,
        settings: Settings | None = None,
    ) -> None:
        self.db = db
        self.redis_mgr = redis_mgr
        self.settings = settings or get_settings()
        self.users = UserRepository(db)
        self.identities = AuthIdentityRepository(db)
        self.sessions = SessionRepository(db)
        self.email_verifications = TokenVerificationRepository(db, Collections.EMAIL_VERIFICATIONS)
        self.password_resets = TokenVerificationRepository(db, Collections.PASSWORD_RESETS)
        self.auth_challenges = AuthChallengeRepository(db)
        self.user_settings = UserSettingsRepository(db)
        self.activity_logs = ActivityLogRepository(db)
        self.audit_logs = AuditLogRepository(db)
        self.email_service = EmailService(self.settings)

    async def _issue_session_tokens(
        self,
        *,
        user: dict[str, Any],
        auth_provider: AuthProvider,
        ip_address: str | None,
        user_agent: str | None,
    ) -> AuthSessionResult:
        now = utc_now()
        raw_refresh = generate_opaque_token(48)
        refresh_hash = hash_token(raw_refresh)
        token_family_id = generate_opaque_token(16)
        expires_at = now + timedelta(days=self.settings.REFRESH_TOKEN_EXPIRE_DAYS)

        session_doc = await self.sessions.insert_one(
            {
                "user_id": user["_id"],
                "refresh_token_hash": refresh_hash,
                "previous_token_hashes": [],
                "auth_provider": auth_provider,
                "user_agent": (user_agent or "")[:300] or None,
                "ip_address": ip_address,
                "token_family_id": token_family_id,
                "expires_at": expires_at,
                "last_used_at": now,
                "revoked_at": None,
                "revoked_reason": None,
            }
        )

        access_token, _ = create_access_token(
            user_id=str(user["_id"]),
            session_id=str(session_doc["_id"]),
            role=str(user["role"]),
            is_verified=bool(user.get("is_verified", False)),
            settings=self.settings,
        )
        csrf_token = generate_csrf_token()
        is_verified = bool(user.get("is_verified", False))

        return AuthSessionResult(
            is_authenticated=True,
            is_verified=is_verified,
            verification_required=not is_verified,
            show_verification_popup=not is_verified,
            user=_user_doc_to_public(user),
            access_token=access_token,
            refresh_token=raw_refresh,
            expires_in=self.settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
            csrf_token=csrf_token,
            requires_email_completion=bool(user.get("requires_email_completion", False)),
        )

    async def register(
        self,
        payload: RegisterRequest,
        *,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> AuthSessionResult:
        email_norm = normalize_email(payload.email)
        validate_signup_password(payload.password)
        tz_name = validate_timezone_name(payload.timezone)

        existing = await self.users.find_by_email(email_norm)
        if existing is None:
            existing = await self.db[Collections.USERS].find_one({"email": email_norm}, {"_id": 1})
        if existing is not None:
            raise ConflictException(
                message="This email is already registered. Please log in instead.",
                code=ErrorCode.CONFLICT,
            )

        orphaned_identity = await self.identities.find_by_provider(
            AuthProvider.LOCAL.value, email_norm
        )
        if orphaned_identity is not None:
            if await self.users.find_by_id(orphaned_identity["user_id"]) is None:
                await self.db[Collections.AUTH_IDENTITIES].delete_one(
                    {"_id": orphaned_identity["_id"]}
                )

        now = utc_now()
        pw_hash = hash_password(payload.password)

        try:
            user_doc = await self.users.insert_one(
                {
                    "name": payload.name.strip(),
                    "email": email_norm,
                    "email_normalized": email_norm,
                    "password_hash": pw_hash,
                    "role": UserRole.USER,  # Always enforce standard user role
                    "status": UserStatus.ACTIVE,
                    "is_verified": False,
                    "verified_at": None,
                    "avatar_url": None,
                    "timezone": tz_name,
                    "language": payload.language.strip() or "en",
                    "failed_login_attempts": 0,
                    "locked_until": None,
                    "last_login_at": now,
                }
            )
        except DuplicateKeyError as exc:
            raise ConflictException(
                message="This email is already registered. Please log in instead.",
                code=ErrorCode.CONFLICT,
            ) from exc

        await self.identities.insert_one(
            {
                "user_id": user_doc["_id"],
                "provider": AuthProvider.LOCAL,
                "provider_user_id": email_norm,
                "email": email_norm,
                "email_verified": False,
                "profile_data": {},
            }
        )
        await self.user_settings.get_or_create(
            user_doc["_id"],
            default_timezone=tz_name,
            default_language=user_doc["language"],
        )
        await self.activity_logs.record(
            user_id=user_doc["_id"],
            action="auth.register",
            resource_type="user",
            resource_id=str(user_doc["_id"]),
            ip_address=ip_address,
        )
        await self.audit_logs.record(
            actor_id=user_doc["_id"],
            actor_role=UserRole.USER,
            action="auth.register",
            target_type="user",
            target_id=str(user_doc["_id"]),
            ip_address=ip_address,
        )

        return await self._issue_session_tokens(
            user=user_doc,
            auth_provider=AuthProvider.LOCAL,
            ip_address=ip_address,
            user_agent=user_agent,
        )

    async def login(
        self,
        payload: LoginRequest,
        *,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> AuthSessionResult:
        email_norm = normalize_email(payload.email)
        user = await self.users.find_by_email(email_norm, include_password=True)

        if user is None or not user.get("password_hash"):
            raise UnauthorizedException(
                message="Invalid email or password.",
                code=ErrorCode.INVALID_CREDENTIALS,
            )

        now = utc_now()
        locked_until = ensure_utc(user.get("locked_until"))
        if locked_until and locked_until > now:
            raise UnauthorizedException(
                message="Account temporarily locked due to repeated failed login attempts. Try again later.",
                code=ErrorCode.INVALID_CREDENTIALS,
            )

        if user.get("status") != UserStatus.ACTIVE:
            raise UnauthorizedException(
                message="Invalid email or password.",
                code=ErrorCode.INVALID_CREDENTIALS,
            )

        if not verify_password(payload.password, user["password_hash"]):
            attempts = int(user.get("failed_login_attempts", 0)) + 1
            updates: dict[str, Any] = {"failed_login_attempts": attempts, "updated_at": now}
            if attempts >= 5:
                updates["locked_until"] = now + timedelta(minutes=15)
            await self.db[Collections.USERS].update_one({"_id": user["_id"]}, {"$set": updates})
            await self.audit_logs.record(
                actor_id=user["_id"],
                actor_role=str(user.get("role")),
                action="auth.login_failed",
                target_type="user",
                target_id=str(user["_id"]),
                status="failed",
                ip_address=ip_address,
            )
            raise UnauthorizedException(
                message="Invalid email or password.",
                code=ErrorCode.INVALID_CREDENTIALS,
            )

        await self.db[Collections.USERS].update_one(
            {"_id": user["_id"]},
            {
                "$set": {
                    "failed_login_attempts": 0,
                    "locked_until": None,
                    "updated_at": now,
                }
            },
        )

        if bool(user.get("two_factor_enabled", False)):
            challenge = await self._create_and_send_otp_challenge(
                user=user,
                purpose=OtpPurpose.LOGIN_2FA,
                metadata={"auth_provider": AuthProvider.LOCAL.value},
            )
            await self.audit_logs.record(
                actor_id=user["_id"],
                actor_role=str(user.get("role")),
                action="auth.login_2fa_challenged",
                target_type="user",
                target_id=str(user["_id"]),
                ip_address=ip_address,
                details={"challenge_id": challenge.challenge_id},
            )
            return AuthSessionResult(
                is_authenticated=False,
                is_verified=bool(user.get("is_verified", False)),
                verification_required=not bool(user.get("is_verified", False)),
                show_verification_popup=False,
                requires_2fa=True,
                challenge_id=challenge.challenge_id,
                masked_email=challenge.masked_email,
                expires_in=challenge.expires_in,
                resend_after=challenge.resend_after,
                method=challenge.method,
                user=None,
            )

        await self.db[Collections.USERS].update_one(
            {"_id": user["_id"]},
            {"$set": {"last_login_at": now, "updated_at": now}},
        )
        user["last_login_at"] = now
        user["updated_at"] = now
        await self.activity_logs.record(
            user_id=user["_id"],
            action="auth.login",
            resource_type="user",
            resource_id=str(user["_id"]),
            ip_address=ip_address,
        )

        return await self._issue_session_tokens(
            user=user,
            auth_provider=AuthProvider.LOCAL,
            ip_address=ip_address,
            user_agent=user_agent,
        )

    async def refresh_session(
        self,
        raw_refresh_token: str,
        *,
        ip_address: str | None = None,
    ) -> AuthSessionResult:
        if not raw_refresh_token:
            raise UnauthorizedException(
                message="Refresh token is required.",
                code=ErrorCode.TOKEN_INVALID,
            )

        incoming_hash = hash_token(raw_refresh_token)
        session = await self.sessions.find_by_refresh_hash(incoming_hash)

        if session is None:
            # Check whether an already-rotated token was replayed!
            reused_session = await self.db[Collections.SESSIONS].find_one(
                {"previous_token_hashes": incoming_hash}
            )
            if reused_session is not None:
                await self.sessions.revoke_family(
                    reused_session["token_family_id"], reason="refresh_token_reuse"
                )
                await self.audit_logs.record(
                    actor_id=reused_session["user_id"],
                    actor_role=None,
                    action="auth.refresh_token_reuse_detected",
                    target_type="session",
                    target_id=str(reused_session["_id"]),
                    status="blocked",
                    ip_address=ip_address,
                )
                raise UnauthorizedException(
                    message="Refresh token reuse detected. Session family has been revoked.",
                    code=ErrorCode.TOKEN_REUSE_DETECTED,
                )
            raise UnauthorizedException(
                message="Invalid refresh token.",
                code=ErrorCode.TOKEN_INVALID,
            )

        now = utc_now()
        if session.get("revoked_at") is not None:
            await self.sessions.revoke_family(
                session["token_family_id"], reason="revoked_token_reuse"
            )
            raise UnauthorizedException(
                message="Session has been revoked.",
                code=ErrorCode.TOKEN_REUSE_DETECTED,
            )

        expires_at = ensure_utc(session.get("expires_at"))
        if expires_at is None or expires_at <= now:
            raise UnauthorizedException(
                message="Refresh token has expired.",
                code=ErrorCode.TOKEN_EXPIRED,
            )

        user = await self.users.find_safe_by_id(session["user_id"])
        if user is None or user.get("status") != UserStatus.ACTIVE:
            await self.sessions.revoke_session(session["_id"], reason="inactive_user")
            raise UnauthorizedException(message="Account is inactive.")

        new_raw_refresh = generate_opaque_token(48)
        new_hash = hash_token(new_raw_refresh)
        new_expires_at = now + timedelta(days=self.settings.REFRESH_TOKEN_EXPIRE_DAYS)

        rotated = await self.db[Collections.SESSIONS].find_one_and_update(
            {
                "_id": session["_id"],
                "refresh_token_hash": incoming_hash,
                "revoked_at": None,
                "expires_at": {"$gt": now},
            },
            {
                "$set": {
                    "refresh_token_hash": new_hash,
                    "expires_at": new_expires_at,
                    "last_used_at": now,
                    "updated_at": now,
                },
                "$push": {
                    "previous_token_hashes": {
                        "$each": [incoming_hash],
                        "$slice": -20,
                    }
                },
            },
            return_document=ReturnDocument.AFTER,
        )

        if rotated is None:
            await self.sessions.revoke_family(
                session["token_family_id"], reason="concurrent_refresh_reuse"
            )
            raise UnauthorizedException(
                message="Refresh token already used. Session family revoked.",
                code=ErrorCode.TOKEN_REUSE_DETECTED,
            )

        access_token, _ = create_access_token(
            user_id=str(user["_id"]),
            session_id=str(rotated["_id"]),
            role=str(user["role"]),
            is_verified=bool(user.get("is_verified", False)),
            settings=self.settings,
        )
        csrf_token = generate_csrf_token()
        is_verified = bool(user.get("is_verified", False))

        return AuthSessionResult(
            is_authenticated=True,
            is_verified=is_verified,
            verification_required=not is_verified,
            show_verification_popup=not is_verified,
            user=_user_doc_to_public(user),
            access_token=access_token,
            refresh_token=new_raw_refresh,
            expires_in=self.settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
            csrf_token=csrf_token,
        )

    async def logout(self, user_id: ObjectId, session_id: str) -> None:
        sid = to_object_id(session_id, field_name="session_id")
        await self.sessions.revoke_session(sid, reason="logout")
        await self.activity_logs.record(
            user_id=user_id,
            action="auth.logout",
            resource_type="session",
            resource_id=session_id,
        )

    async def logout_all(self, user_id: ObjectId) -> int:
        count = await self.sessions.revoke_all_for_user(user_id, reason="logout_all")
        await self.activity_logs.record(
            user_id=user_id,
            action="auth.logout_all",
            resource_type="user",
            resource_id=str(user_id),
            metadata={"revoked_sessions": count},
        )
        return count

    async def list_sessions(
        self, user_id: ObjectId, current_session_id: str | None
    ) -> list[SessionInfo]:
        docs = await self.sessions.list_active_for_user(user_id)
        return [
            SessionInfo(
                id=str(doc["_id"]),
                user_agent=doc.get("user_agent"),
                ip_address=doc.get("ip_address"),
                auth_provider=AuthProvider(doc.get("auth_provider", AuthProvider.LOCAL)),
                is_current=str(doc["_id"]) == str(current_session_id),
                created_at=doc["created_at"],
                last_used_at=doc["last_used_at"],
                expires_at=doc["expires_at"],
            )
            for doc in docs
        ]

    async def revoke_session(self, user_id: ObjectId, target_session_id: str) -> None:
        sid = to_object_id(target_session_id, field_name="session_id")
        session = await self.sessions.find_owned_by_id(sid, user_id)
        if session is None:
            raise NotFoundException(message="Session not found.")
        await self.sessions.revoke_session(sid, reason="user_revoked")

    async def send_verification_email(self, user: dict[str, Any]) -> dict[str, Any]:
        if user.get("is_verified", False):
            return {"sent": False, "already_verified": True}

        if not self.settings.email_configured:
            raise ExternalProviderException(
                message=(
                    "Verification email could not be sent because transactional email delivery is "
                    "not configured."
                ),
                code=ErrorCode.PROVIDER_UNCONFIGURED,
                status_code=503,
            )

        frontend_ok, frontend_issue = self.settings.validate_frontend_url()
        if not frontend_ok:
            raise ExternalProviderException(
                message=frontend_issue or "Invalid FRONTEND_URL configuration.",
                code=ErrorCode.PROVIDER_UNCONFIGURED,
                status_code=503,
            )

        user_id = user["_id"]
        cooldown_key = f"verify_cooldown:{user_id}"
        try:
            redis_client = self.redis_mgr.get_async_client()
            if await redis_client.exists(cooldown_key):
                ttl = await redis_client.ttl(cooldown_key)
                raise RateLimitException(
                    message="Please wait before requesting another verification email.",
                    retry_after=max(1, int(ttl)),
                )
        except RedisError as exc:
            raise ExternalProviderException(
                message="Verification rate-limit service is temporarily unavailable.",
                code=ErrorCode.PROVIDER_ERROR,
                status_code=503,
            ) from exc

        since_24h = utc_now() - timedelta(hours=24)
        daily_count = await self.email_verifications.count_created_since(user_id, since_24h)
        if daily_count >= self.settings.VERIFICATION_DAILY_LIMIT:
            raise RateLimitException(
                message="Daily email verification limit reached. Please try again tomorrow.",
                retry_after=3600,
            )

        raw_token = generate_opaque_token(32)
        token_hash = hash_token(raw_token)
        expires_at = utc_after(minutes=self.settings.EMAIL_VERIFICATION_EXPIRE_MINUTES)

        await self.email_verifications.create_token(
            user_id=user_id,
            email_normalized=user["email_normalized"],
            token_hash=token_hash,
            expires_at=expires_at,
        )

        subject, html_body, text_body = self.email_service.build_verification_email(
            name=user["name"], token=raw_token, expires_at=expires_at
        )
        try:
            task_id = await asyncio.to_thread(
                self.email_service.enqueue_email,
                to_email=user["email"],
                subject=subject,
                html_body=html_body,
                text_body=text_body,
            )
        except ExternalProviderException:
            await self.db[Collections.EMAIL_VERIFICATIONS].delete_one({"token_hash": token_hash})
            raise
        if not task_id:
            await self.db[Collections.EMAIL_VERIFICATIONS].delete_one({"token_hash": token_hash})
            raise ExternalProviderException(
                message="Failed to send verification email. Please try again later.",
                code=ErrorCode.PROVIDER_ERROR,
                status_code=502,
            )

        try:
            await redis_client.set(
                cooldown_key,
                "1",
                ex=self.settings.VERIFICATION_RESEND_COOLDOWN_SECONDS,
            )
        except RedisError:
            logger.warning("verify_cooldown_store_unavailable", user_id=str(user_id))

        await self.activity_logs.record(
            user_id=user_id,
            action="auth.verification_sent",
            resource_type="user",
            resource_id=str(user_id),
        )

        return {
            "sent": True,
            "already_verified": False,
            "expires_in_minutes": self.settings.EMAIL_VERIFICATION_EXPIRE_MINUTES,
            "expires_at_ist": format_datetime_display(expires_at),
            "expires_date_ist": format_date_display(expires_at),
            "expires_time_ist": format_time_display(expires_at),
            "display_timezone": DEFAULT_TIMEZONE,
            "task_id": task_id,
        }

    async def verify_email(self, raw_token: str) -> UserPublic:
        token_hash = hash_token(raw_token)
        consumed = await self.email_verifications.consume_token(token_hash)
        resend_details = {
            "can_resend": True,
            "resend_endpoint": f"{self.settings.API_PREFIX}/auth/send-verification",
        }
        if consumed is None:
            existing = await self.db[Collections.EMAIL_VERIFICATIONS].find_one(
                {"token_hash": token_hash}
            )
            if existing is not None:
                expires_at = ensure_utc(existing.get("expires_at"))
                if expires_at and expires_at <= utc_now():
                    raise UnauthorizedException(
                        message="Verification token has expired. Please request a new verification email.",
                        code=ErrorCode.TOKEN_EXPIRED,
                        details=resend_details,
                    )
                if existing.get("consumed_at") is not None:
                    raise UnauthorizedException(
                        message="Verification token has already been used.",
                        code=ErrorCode.TOKEN_INVALID,
                        details=resend_details,
                    )
            raise UnauthorizedException(
                message="Invalid verification token. Please request a new verification email.",
                code=ErrorCode.TOKEN_INVALID,
                details=resend_details,
            )

        updated_user = await self.users.mark_verified(consumed["user_id"])
        if updated_user is None:
            raise NotFoundException(message="Account not found.")

        await self.email_verifications.invalidate_pending_for_user(consumed["user_id"])

        await self.db[Collections.AUTH_IDENTITIES].update_one(
            {"user_id": consumed["user_id"], "provider": AuthProvider.LOCAL},
            {"$set": {"email_verified": True, "updated_at": utc_now()}},
        )
        await self.redis_mgr.invalidate_user_cache(str(consumed["user_id"]))
        await self.activity_logs.record(
            user_id=consumed["user_id"],
            action="auth.email_verified",
            resource_type="user",
            resource_id=str(consumed["user_id"]),
        )
        return _user_doc_to_public(updated_user)

    def _build_otp_email_payload(
        self,
        *,
        purpose: str,
        user: dict[str, Any],
        otp: str,
        expires_at: Any,
    ) -> tuple[str, str, str]:
        if purpose == OtpPurpose.PASSWORD_RESET:
            return self.email_service.build_password_reset_otp_email(
                name=user["name"], otp=otp, expires_at=expires_at
            )
        if purpose == OtpPurpose.LOGIN_2FA:
            return self.email_service.build_login_2fa_otp_email(
                name=user["name"], otp=otp, expires_at=expires_at
            )
        if purpose == OtpPurpose.ENABLE_2FA:
            return self.email_service.build_enable_2fa_otp_email(
                name=user["name"], otp=otp, expires_at=expires_at
            )
        if purpose == OtpPurpose.DISABLE_2FA:
            return self.email_service.build_disable_2fa_otp_email(
                name=user["name"], otp=otp, expires_at=expires_at
            )
        raise ValidationException(message="Unsupported verification purpose.")

    async def _send_otp_email(
        self,
        *,
        purpose: str,
        user: dict[str, Any],
        otp: str,
        expires_at: Any,
    ) -> str:
        if not self.settings.email_configured:
            raise ExternalProviderException(
                message=(
                    "Verification email could not be sent because transactional email delivery is "
                    "not configured."
                ),
                code=ErrorCode.PROVIDER_UNCONFIGURED,
                status_code=503,
            )
        subject, html_body, text_body = self._build_otp_email_payload(
            purpose=purpose, user=user, otp=otp, expires_at=expires_at
        )
        task_id = await asyncio.to_thread(
            self.email_service.enqueue_email,
            to_email=user["email"],
            subject=subject,
            html_body=html_body,
            text_body=text_body,
        )
        if not task_id:
            raise ExternalProviderException(
                message="Failed to send verification email. Please try again later.",
                code=ErrorCode.PROVIDER_ERROR,
                status_code=502,
            )
        return task_id

    async def _send_security_notification(
        self,
        *,
        user: dict[str, Any],
        subject: str,
        html_body: str,
        text_body: str,
    ) -> None:
        if not self.settings.email_configured:
            return
        try:
            await asyncio.to_thread(
                self.email_service.enqueue_email,
                to_email=user["email"],
                subject=subject,
                html_body=html_body,
                text_body=text_body,
            )
        except Exception as exc:
            logger.warning(
                "security_notification_email_failed",
                user_id=str(user.get("_id")),
                error=type(exc).__name__,
            )

    async def _create_and_send_otp_challenge(
        self,
        *,
        user: dict[str, Any],
        purpose: str,
        metadata: dict[str, Any] | None = None,
    ) -> OtpChallengeOut:
        user_id = user["_id"]
        since_24h = utc_now() - timedelta(hours=24)
        daily_count = await self.auth_challenges.count_created_since(user_id, since_24h)
        if daily_count >= self.settings.OTP_DAILY_LIMIT:
            raise RateLimitException(
                message="Daily verification code limit reached. Please try again later.",
                retry_after=3600,
            )

        await self.auth_challenges.invalidate_pending_for_user(user_id, purpose)
        challenge_id = generate_opaque_token(24)
        otp = generate_numeric_otp(6)
        otp_digest = compute_otp_digest(
            challenge_id=challenge_id,
            purpose=purpose,
            otp=otp,
            settings=self.settings,
        )
        expires_at = utc_after(minutes=self.settings.OTP_EXPIRE_MINUTES)
        cleanup_at = expires_at + timedelta(hours=24)

        await self.auth_challenges.create_challenge(
            challenge_id=challenge_id,
            user_id=user_id,
            email_normalized=user["email_normalized"],
            purpose=purpose,
            otp_digest=otp_digest,
            expires_at=expires_at,
            cleanup_at=cleanup_at,
            metadata=metadata,
        )

        try:
            await self._send_otp_email(
                purpose=purpose, user=user, otp=otp, expires_at=expires_at
            )
        except Exception:
            await self.auth_challenges.delete_by_challenge_id(challenge_id)
            raise

        return OtpChallengeOut(
            sent=True,
            challenge_id=challenge_id,
            masked_email=mask_email(user["email"]),
            expires_in=self.settings.OTP_EXPIRE_MINUTES * 60,
            resend_after=self.settings.OTP_RESEND_COOLDOWN_SECONDS,
            method="email",
        )

    async def _verify_otp_challenge(
        self,
        *,
        challenge_id: str,
        otp: str,
        expected_purpose: str,
        expected_user_id: ObjectId | None = None,
    ) -> dict[str, Any]:
        doc = await self.auth_challenges.find_by_challenge_id(challenge_id)
        if doc is None:
            raise UnauthorizedException(
                message="Invalid or expired verification code.",
                code=ErrorCode.OTP_INVALID,
            )
        if expected_user_id is not None and str(doc.get("user_id")) != str(expected_user_id):
            raise UnauthorizedException(
                message="Verification challenge does not belong to the authenticated account.",
                code=ErrorCode.OTP_INVALID,
            )
        if doc.get("purpose") != expected_purpose:
            raise UnauthorizedException(
                message="This verification code is not valid for the requested action.",
                code=ErrorCode.OTP_INVALID,
            )
        max_attempts = self.settings.OTP_MAX_ATTEMPTS
        if int(doc.get("attempt_count", 0)) >= max_attempts:
            raise RateLimitException(
                message="Maximum verification attempts exceeded. Please request a new verification code.",
                retry_after=300,
            )
        if doc.get("consumed_at") is not None or doc.get("invalidated_at") is not None:
            raise UnauthorizedException(
                message="This verification code has already been used or replaced. Please request a new code.",
                code=ErrorCode.OTP_INVALID,
            )
        expires_at = ensure_utc(doc.get("expires_at"))
        if expires_at is None or expires_at <= utc_now():
            raise UnauthorizedException(
                message="Verification code has expired. Please request a new code.",
                code=ErrorCode.OTP_EXPIRED,
            )

        is_match = verify_otp_digest(
            challenge_id=challenge_id,
            purpose=expected_purpose,
            otp=otp,
            expected_digest=str(doc["otp_digest"]),
            settings=self.settings,
        )
        if not is_match:
            updated = await self.auth_challenges.increment_attempt(
                challenge_id=challenge_id,
                purpose=expected_purpose,
                max_attempts=max_attempts,
            )
            attempts_now = int(updated.get("attempt_count", max_attempts)) if updated else max_attempts
            if attempts_now >= max_attempts:
                raise RateLimitException(
                    message="Maximum verification attempts exceeded. Please request a new verification code.",
                    retry_after=300,
                )
            remaining = max(0, max_attempts - attempts_now)
            raise UnauthorizedException(
                message=f"Invalid verification code. {remaining} attempt(s) remaining.",
                code=ErrorCode.OTP_INVALID,
                details={"remaining_attempts": remaining},
            )

        consumed = await self.auth_challenges.consume_if_valid(
            challenge_id=challenge_id,
            purpose=expected_purpose,
            otp_digest=str(doc["otp_digest"]),
            max_attempts=max_attempts,
        )
        if consumed is None:
            raise UnauthorizedException(
                message="Verification code is no longer valid. Please request a new code.",
                code=ErrorCode.OTP_INVALID,
            )
        return consumed

    async def forgot_password(
        self, email: str, *, ip_address: str | None = None
    ) -> OtpChallengeOut:
        email_norm = normalize_email(email)
        cooldown_key = f"fp_otp_cooldown:{hash_token(email_norm)}"
        redis_client = self.redis_mgr.get_async_client()
        try:
            if await redis_client.exists(cooldown_key):
                ttl = await redis_client.ttl(cooldown_key)
                raise RateLimitException(
                    message="Please wait before requesting another verification code.",
                    retry_after=max(1, int(ttl)),
                )
        except RedisError as exc:
            raise ExternalProviderException(
                message="Rate-limit store is temporarily unavailable.",
                code=ErrorCode.PROVIDER_ERROR,
                status_code=503,
            ) from exc

        user = await self.users.find_by_email(email_norm, include_password=True)
        is_eligible = (
            user is not None
            and user.get("status") == UserStatus.ACTIVE
            and bool(user.get("password_hash"))
        )
        if not is_eligible:
            try:
                await redis_client.set(
                    cooldown_key, "1", ex=self.settings.OTP_RESEND_COOLDOWN_SECONDS
                )
            except RedisError:
                logger.warning("fp_cooldown_store_unavailable")
            return OtpChallengeOut(
                sent=True,
                challenge_id=generate_opaque_token(24),
                masked_email=mask_email(email_norm),
                expires_in=self.settings.OTP_EXPIRE_MINUTES * 60,
                resend_after=self.settings.OTP_RESEND_COOLDOWN_SECONDS,
                method="email",
            )

        assert user is not None
        challenge = await self._create_and_send_otp_challenge(
            user=user,
            purpose=OtpPurpose.PASSWORD_RESET,
            metadata={"ip_address": ip_address},
        )
        try:
            await redis_client.set(
                cooldown_key, "1", ex=self.settings.OTP_RESEND_COOLDOWN_SECONDS
            )
        except RedisError:
            logger.warning("fp_cooldown_store_unavailable", user_id=str(user["_id"]))

        await self.audit_logs.record(
            actor_id=user["_id"],
            actor_role=str(user.get("role")),
            action="auth.password_reset_otp_requested",
            target_type="user",
            target_id=str(user["_id"]),
            ip_address=ip_address,
            details={"challenge_id": challenge.challenge_id},
        )
        return challenge

    async def verify_password_reset_otp(
        self,
        *,
        challenge_id: str,
        otp: str,
        ip_address: str | None = None,
    ) -> dict[str, Any]:
        consumed = await self._verify_otp_challenge(
            challenge_id=challenge_id,
            otp=otp,
            expected_purpose=OtpPurpose.PASSWORD_RESET,
        )
        user = await self.users.find_by_id(consumed["user_id"])
        if user is None or user.get("status") != UserStatus.ACTIVE or not user.get("password_hash"):
            raise UnauthorizedException(
                message="This account is not eligible for password reset.",
                code=ErrorCode.UNAUTHORIZED,
            )

        await self.password_resets.invalidate_pending_for_user(user["_id"])
        raw_token = generate_opaque_token(32)
        token_hash = hash_token(raw_token)
        expires_at = utc_after(minutes=self.settings.PASSWORD_RESET_TOKEN_EXPIRE_MINUTES)
        await self.password_resets.create_token(
            user_id=user["_id"],
            email_normalized=user["email_normalized"],
            token_hash=token_hash,
            expires_at=expires_at,
        )
        await self.audit_logs.record(
            actor_id=user["_id"],
            actor_role=str(user.get("role")),
            action="auth.password_reset_otp_verified",
            target_type="user",
            target_id=str(user["_id"]),
            ip_address=ip_address,
            details={"challenge_id": challenge_id},
        )
        return {
            "verified": True,
            "reset_token": raw_token,
            "expires_in": self.settings.PASSWORD_RESET_TOKEN_EXPIRE_MINUTES * 60,
        }

    async def reset_password(
        self, raw_token: str, new_password: str, *, ip_address: str | None = None
    ) -> None:
        validate_password_strength(new_password)
        token_hash = hash_token(raw_token)
        now = utc_now()
        existing_token = await self.db[Collections.PASSWORD_RESETS].find_one(
            {"token_hash": token_hash}
        )
        if (
            existing_token is None
            or existing_token.get("consumed_at") is not None
            or (ensure_utc(existing_token.get("expires_at")) or now) <= now
        ):
            raise UnauthorizedException(
                message="Password reset authorization is invalid or has expired.",
                code=ErrorCode.TOKEN_INVALID,
            )

        user = await self.users.find_by_id(existing_token["user_id"])
        if user is None or user.get("status") != UserStatus.ACTIVE:
            raise UnauthorizedException(
                message="Account is unavailable for password reset.",
                code=ErrorCode.TOKEN_INVALID,
            )
        if not user.get("password_hash"):
            raise UnauthorizedException(
                message="Accounts registered with Google sign-in cannot set a local password via password reset.",
                code=ErrorCode.FORBIDDEN,
            )

        validate_password_strength(new_password, email=user.get("email"))

        consumed = await self.password_resets.consume_token(token_hash)
        if consumed is None:
            raise UnauthorizedException(
                message="Password reset authorization is invalid or has expired.",
                code=ErrorCode.TOKEN_INVALID,
            )

        new_hash = hash_password(new_password)
        await self.users.update_password(consumed["user_id"], new_hash)
        await self.password_resets.invalidate_pending_for_user(consumed["user_id"])
        await self.auth_challenges.invalidate_pending_for_user(
            consumed["user_id"], OtpPurpose.PASSWORD_RESET
        )
        await self.sessions.revoke_all_for_user(consumed["user_id"], reason="password_reset")
        await self.redis_mgr.invalidate_user_cache(str(consumed["user_id"]))

        subject, html_body, text_body = self.email_service.build_password_changed_email(
            name=user["name"], changed_at=utc_now()
        )
        await self._send_security_notification(
            user=user, subject=subject, html_body=html_body, text_body=text_body
        )

        await self.audit_logs.record(
            actor_id=consumed["user_id"],
            actor_role=str(user.get("role")),
            action="auth.password_reset_completed",
            target_type="user",
            target_id=str(consumed["user_id"]),
            ip_address=ip_address,
        )

    async def verify_2fa_login(
        self,
        *,
        challenge_id: str,
        otp: str,
        ip_address: str | None = None,
        user_agent: str | None = None,
    ) -> AuthSessionResult:
        consumed = await self._verify_otp_challenge(
            challenge_id=challenge_id,
            otp=otp,
            expected_purpose=OtpPurpose.LOGIN_2FA,
        )
        user = await self.users.find_safe_by_id(consumed["user_id"])
        if user is None or user.get("status") != UserStatus.ACTIVE:
            raise UnauthorizedException(
                message="Account is inactive or unavailable.",
                code=ErrorCode.UNAUTHORIZED,
            )

        now = utc_now()
        await self.db[Collections.USERS].update_one(
            {"_id": user["_id"]},
            {"$set": {"last_login_at": now, "updated_at": now}},
        )
        user["last_login_at"] = now
        user["updated_at"] = now

        provider_raw = (consumed.get("metadata") or {}).get("auth_provider", AuthProvider.LOCAL.value)
        try:
            auth_provider = AuthProvider(provider_raw)
        except ValueError:
            auth_provider = AuthProvider.LOCAL

        await self.activity_logs.record(
            user_id=user["_id"],
            action="auth.login_2fa_verified",
            resource_type="user",
            resource_id=str(user["_id"]),
            ip_address=ip_address,
            metadata={"provider": auth_provider.value},
        )
        await self.audit_logs.record(
            actor_id=user["_id"],
            actor_role=str(user.get("role")),
            action="auth.login_2fa_verified",
            target_type="user",
            target_id=str(user["_id"]),
            ip_address=ip_address,
            details={"challenge_id": challenge_id},
        )

        return await self._issue_session_tokens(
            user=user,
            auth_provider=auth_provider,
            ip_address=ip_address,
            user_agent=user_agent,
        )

    async def resend_otp_challenge(
        self,
        *,
        challenge_id: str,
        current_user: dict[str, Any] | None = None,
    ) -> OtpChallengeOut:
        doc = await self.auth_challenges.find_by_challenge_id(challenge_id)
        if (
            doc is None
            or doc.get("consumed_at") is not None
            or doc.get("invalidated_at") is not None
        ):
            raise UnauthorizedException(
                message="Verification challenge is invalid, expired, or already used.",
                code=ErrorCode.OTP_INVALID,
            )

        purpose = str(doc["purpose"])
        if purpose in (OtpPurpose.ENABLE_2FA, OtpPurpose.DISABLE_2FA):
            if current_user is None or str(doc["user_id"]) != str(current_user["_id"]):
                raise UnauthorizedException(
                    message="Authentication is required to resend this verification code.",
                    code=ErrorCode.UNAUTHORIZED,
                )

        now = utc_now()
        last_sent = ensure_utc(doc.get("last_sent_at"))
        if last_sent is not None:
            elapsed = (now - last_sent).total_seconds()
            if elapsed < self.settings.OTP_RESEND_COOLDOWN_SECONDS:
                retry_after = max(1, int(self.settings.OTP_RESEND_COOLDOWN_SECONDS - elapsed))
                raise RateLimitException(
                    message=f"Please wait {retry_after} seconds before requesting a new verification code.",
                    retry_after=retry_after,
                )

        if int(doc.get("resend_count", 0)) >= self.settings.OTP_MAX_RESENDS_PER_CHALLENGE:
            raise RateLimitException(
                message="Maximum resend limit reached for this verification session. Please restart the flow.",
                retry_after=300,
            )

        user = await self.users.find_safe_by_id(doc["user_id"])
        if user is None or user.get("status") != UserStatus.ACTIVE:
            raise UnauthorizedException(message="Associated account is unavailable.")

        new_otp = generate_numeric_otp(6)
        new_digest = compute_otp_digest(
            challenge_id=challenge_id,
            purpose=purpose,
            otp=new_otp,
            settings=self.settings,
        )
        new_expires_at = utc_after(minutes=self.settings.OTP_EXPIRE_MINUTES)
        new_cleanup_at = new_expires_at + timedelta(hours=24)

        await self._send_otp_email(
            purpose=purpose, user=user, otp=new_otp, expires_at=new_expires_at
        )

        updated = await self.auth_challenges.update_resent_otp(
            challenge_id=challenge_id,
            purpose=purpose,
            new_otp_digest=new_digest,
            new_expires_at=new_expires_at,
            new_cleanup_at=new_cleanup_at,
            max_resends=self.settings.OTP_MAX_RESENDS_PER_CHALLENGE,
        )
        if updated is None:
            raise RateLimitException(
                message="Verification challenge could not be refreshed. Please start again.",
                retry_after=60,
            )

        return OtpChallengeOut(
            sent=True,
            challenge_id=challenge_id,
            masked_email=mask_email(user["email"]),
            expires_in=self.settings.OTP_EXPIRE_MINUTES * 60,
            resend_after=self.settings.OTP_RESEND_COOLDOWN_SECONDS,
            method="email",
        )

    async def get_two_factor_status(self, user: dict[str, Any]) -> TwoFactorStatusOut:
        user_full = await self.users.find_by_id(user["_id"])
        if user_full is None:
            raise NotFoundException(message="Account not found.")
        identities = await self.identities.list_for_user(user["_id"])
        providers = sorted({str(i.get("provider")) for i in identities if i.get("provider")})
        return TwoFactorStatusOut(
            two_factor_enabled=bool(user_full.get("two_factor_enabled", False)),
            two_factor_method=str(user_full.get("two_factor_method") or "email"),
            masked_email=mask_email(user_full["email"]),
            email_verified=bool(user_full.get("is_verified", False)),
            has_password=bool(user_full.get("password_hash")),
            auth_providers=providers,
            two_factor_enabled_at=user_full.get("two_factor_enabled_at"),
            two_factor_updated_at=user_full.get("two_factor_updated_at"),
            password_changed_at=user_full.get("password_changed_at"),
        )

    async def _consume_reauth_token(
        self, *, raw_token: str, expected_user_id: ObjectId, expected_session_id: str | None
    ) -> None:
        key = f"reauth:2fa:{hash_token(raw_token)}"
        try:
            raw = await self.redis_mgr.get_async_client().eval(_CONSUME_REDIS_KEY_LUA, 1, key)
        except RedisError as exc:
            raise ExternalProviderException(
                message="Reauthentication service is temporarily unavailable.",
                code=ErrorCode.PROVIDER_ERROR,
                status_code=503,
            ) from exc
        if not raw:
            raise UnauthorizedException(
                message="Reauthentication token is invalid or expired. Please confirm your identity again.",
                code=ErrorCode.TOKEN_INVALID,
            )
        data = json.loads(raw)
        if str(data.get("user_id")) != str(expected_user_id):
            raise UnauthorizedException(
                message="Reauthentication token does not match the active user.",
                code=ErrorCode.UNAUTHORIZED,
            )
        if expected_session_id and str(data.get("session_id")) != str(expected_session_id):
            raise UnauthorizedException(
                message="Reauthentication token does not match the active session.",
                code=ErrorCode.UNAUTHORIZED,
            )

    async def _verify_reauth_for_2fa(
        self,
        *,
        user: dict[str, Any],
        session_id: str | None,
        payload: TwoFactorActionRequest,
    ) -> dict[str, Any]:
        user_full = await self.users.find_by_id(user["_id"])
        if user_full is None:
            raise NotFoundException(message="Account not found.")
        if user_full.get("password_hash"):
            if payload.reauth_token:
                await self._consume_reauth_token(
                    raw_token=payload.reauth_token,
                    expected_user_id=user["_id"],
                    expected_session_id=session_id,
                )
                return user_full
            if not payload.password or not verify_password(
                payload.password, user_full["password_hash"]
            ):
                raise UnauthorizedException(
                    message="Current password confirmation failed.",
                    code=ErrorCode.INVALID_CREDENTIALS,
                )
            return user_full

        if not payload.reauth_token:
            raise UnauthorizedException(
                message="Google reauthentication is required to change Two-Step Verification settings.",
                code=ErrorCode.UNAUTHORIZED,
            )
        await self._consume_reauth_token(
            raw_token=payload.reauth_token,
            expected_user_id=user["_id"],
            expected_session_id=session_id,
        )
        return user_full

    async def request_enable_2fa(
        self,
        user: dict[str, Any],
        payload: TwoFactorActionRequest,
        *,
        session_id: str | None = None,
        ip_address: str | None = None,
    ) -> OtpChallengeOut:
        if not user.get("is_verified", False):
            raise ValidationException(
                message="Please verify your email address before enabling Two-Step Verification.",
                details={"field": "email"},
            )
        user_full = await self._verify_reauth_for_2fa(
            user=user, session_id=session_id, payload=payload
        )
        if bool(user_full.get("two_factor_enabled", False)):
            raise ConflictException(message="Two-Step Verification is already enabled.")

        challenge = await self._create_and_send_otp_challenge(
            user=user_full,
            purpose=OtpPurpose.ENABLE_2FA,
            metadata={"ip_address": ip_address},
        )
        await self.audit_logs.record(
            actor_id=user["_id"],
            actor_role=str(user.get("role")),
            action="auth.2fa_enable_requested",
            target_type="user",
            target_id=str(user["_id"]),
            ip_address=ip_address,
            details={"challenge_id": challenge.challenge_id},
        )
        return challenge

    async def verify_enable_2fa(
        self,
        user: dict[str, Any],
        *,
        challenge_id: str,
        otp: str,
        ip_address: str | None = None,
    ) -> TwoFactorStatusOut:
        if not user.get("is_verified", False):
            raise ValidationException(
                message="Verified email address is required to enable Two-Step Verification."
            )
        await self._verify_otp_challenge(
            challenge_id=challenge_id,
            otp=otp,
            expected_purpose=OtpPurpose.ENABLE_2FA,
            expected_user_id=user["_id"],
        )
        updated = await self.users.set_two_factor_status(
            user["_id"], enabled=True, method="email"
        )
        if updated is None:
            raise NotFoundException(message="Account not found.")
        await self.redis_mgr.invalidate_user_cache(str(user["_id"]))

        subject, html_body, text_body = self.email_service.build_2fa_enabled_email(
            name=updated["name"],
            changed_at=updated.get("two_factor_updated_at") or utc_now(),
        )
        await self._send_security_notification(
            user=updated, subject=subject, html_body=html_body, text_body=text_body
        )
        await self.activity_logs.record(
            user_id=user["_id"],
            action="auth.2fa_enabled",
            resource_type="user",
            resource_id=str(user["_id"]),
            ip_address=ip_address,
        )
        await self.audit_logs.record(
            actor_id=user["_id"],
            actor_role=str(user.get("role")),
            action="auth.2fa_enabled",
            target_type="user",
            target_id=str(user["_id"]),
            ip_address=ip_address,
        )
        return await self.get_two_factor_status(updated)

    async def request_disable_2fa(
        self,
        user: dict[str, Any],
        payload: TwoFactorActionRequest,
        *,
        session_id: str | None = None,
        ip_address: str | None = None,
    ) -> OtpChallengeOut:
        user_full = await self._verify_reauth_for_2fa(
            user=user, session_id=session_id, payload=payload
        )
        if not bool(user_full.get("two_factor_enabled", False)):
            raise ConflictException(message="Two-Step Verification is currently disabled.")

        challenge = await self._create_and_send_otp_challenge(
            user=user_full,
            purpose=OtpPurpose.DISABLE_2FA,
            metadata={"ip_address": ip_address},
        )
        await self.audit_logs.record(
            actor_id=user["_id"],
            actor_role=str(user.get("role")),
            action="auth.2fa_disable_requested",
            target_type="user",
            target_id=str(user["_id"]),
            ip_address=ip_address,
            details={"challenge_id": challenge.challenge_id},
        )
        return challenge

    async def verify_disable_2fa(
        self,
        user: dict[str, Any],
        *,
        challenge_id: str,
        otp: str,
        ip_address: str | None = None,
    ) -> TwoFactorStatusOut:
        await self._verify_otp_challenge(
            challenge_id=challenge_id,
            otp=otp,
            expected_purpose=OtpPurpose.DISABLE_2FA,
            expected_user_id=user["_id"],
        )
        updated = await self.users.set_two_factor_status(
            user["_id"], enabled=False, method="email"
        )
        if updated is None:
            raise NotFoundException(message="Account not found.")
        await self.redis_mgr.invalidate_user_cache(str(user["_id"]))

        subject, html_body, text_body = self.email_service.build_2fa_disabled_email(
            name=updated["name"],
            changed_at=updated.get("two_factor_updated_at") or utc_now(),
        )
        await self._send_security_notification(
            user=updated, subject=subject, html_body=html_body, text_body=text_body
        )
        await self.activity_logs.record(
            user_id=user["_id"],
            action="auth.2fa_disabled",
            resource_type="user",
            resource_id=str(user["_id"]),
            ip_address=ip_address,
        )
        await self.audit_logs.record(
            actor_id=user["_id"],
            actor_role=str(user.get("role")),
            action="auth.2fa_disabled",
            target_type="user",
            target_id=str(user["_id"]),
            ip_address=ip_address,
        )
        return await self.get_two_factor_status(updated)

    async def initiate_google_reauth(
        self,
        *,
        user: dict[str, Any],
        session_id: str,
        browser_bind_token: str | None = None,
        frontend_origin: str | None = None,
        redirect_uri_override: str | None = None,
    ) -> str:
        cfg = self._get_login_oauth_config(
            AuthProvider.GOOGLE,
            redirect_uri_override=redirect_uri_override,
        )
        state = generate_opaque_token(32)
        code_verifier, code_challenge = generate_pkce_pair()
        nonce = generate_opaque_token(24)

        state_dict: dict[str, Any] = {
            "provider": AuthProvider.GOOGLE.value,
            "code_verifier": code_verifier,
            "nonce": nonce,
            "operation": "2fa_reauth",
            "user_id": str(user["_id"]),
            "session_id": session_id,
            "redirect_uri": cfg["redirect_uri"],
            "redirect_to_frontend": True,
            "frontend_origin": frontend_origin,
        }
        if browser_bind_token:
            state_dict["browser_bind_hash"] = hash_token(browser_bind_token)

        try:
            await self.redis_mgr.get_async_client().set(
                f"oauth:login:{state}", json.dumps(state_dict), ex=600
            )
        except RedisError as exc:
            raise ExternalProviderException(
                message="Session state store is temporarily unavailable.",
                code=ErrorCode.PROVIDER_ERROR,
                status_code=503,
            ) from exc

        params: dict[str, str] = {
            "client_id": cfg["client_id"],
            "redirect_uri": cfg["redirect_uri"],
            "response_type": "code",
            "scope": cfg["scope"],
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "nonce": nonce,
            "prompt": "select_account",
            "max_age": "0",
        }
        return f"{cfg['authorize_url']}?{urlencode(params)}"

    async def change_password(
        self,
        user: dict[str, Any],
        payload: ChangePasswordRequest,
        *,
        current_session_id: str | None = None,
    ) -> None:
        user_with_pw = await self.users.find_by_id(user["_id"])
        if user_with_pw is None:
            raise NotFoundException(message="User not found.")
        if user_with_pw.get("password_hash") and not verify_password(
            payload.current_password, user_with_pw["password_hash"]
        ):
            raise UnauthorizedException(
                message="Current password is incorrect.",
                code=ErrorCode.INVALID_CREDENTIALS,
            )
        validate_password_strength(payload.new_password)
        await self.users.update_password(user["_id"], hash_password(payload.new_password))

        # Revoke all other sessions
        query: dict[str, Any] = {"user_id": user["_id"], "revoked_at": None}
        if current_session_id:
            query["_id"] = {"$ne": to_object_id(current_session_id, field_name="session_id")}
        now = utc_now()
        await self.db[Collections.SESSIONS].update_many(
            query,
            {"$set": {"revoked_at": now, "revoked_reason": "password_changed", "updated_at": now}},
        )
        await self.audit_logs.record(
            actor_id=user["_id"],
            actor_role=str(user.get("role")),
            action="auth.password_changed",
            target_type="user",
            target_id=str(user["_id"]),
        )

    async def check_email_availability(self, email: str) -> dict[str, Any]:
        """Check whether an email is already registered via manual signup or OAuth."""
        email_norm = normalize_email(email)
        existing = await self.users.find_by_email(email_norm)
        if existing is None:
            existing = await self.db[Collections.USERS].find_one({"email": email_norm}, {"_id": 1})
        is_registered = existing is not None
        return {
            "email": email_norm,
            "available": not is_registered,
            "registered": is_registered,
            "message": (
                "This email is already registered. Please log in instead."
                if is_registered
                else None
            ),
        }

    # ---------------- Website Social Login OAuth ----------------

    def _get_login_oauth_config(
        self,
        provider: AuthProvider,
        *,
        redirect_uri_override: str | None = None,
    ) -> dict[str, Any]:
        meta_ver = self.settings.META_GRAPH_VERSION
        default_callback = redirect_uri_override or (
            f"{self.settings.BACKEND_URL.rstrip('/')}{self.settings.API_PREFIX}"
            f"/auth/oauth/{provider.value}/callback"
        )
        google_callback = redirect_uri_override or self.settings.GOOGLE_REDIRECT_URI or (
            f"{self.settings.BACKEND_URL.rstrip('/')}{self.settings.API_PREFIX}/auth/google/callback"
        )

        configs: dict[AuthProvider, dict[str, Any]] = {
            AuthProvider.GOOGLE: {
                "client_id": self.settings.GOOGLE_CLIENT_ID,
                "client_secret": self.settings.GOOGLE_CLIENT_SECRET,
                "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth",
                "token_url": "https://oauth2.googleapis.com/token",
                "userinfo_url": "https://openidconnect.googleapis.com/v1/userinfo",
                "scope": "openid email profile",
                "redirect_uri": google_callback,
                "use_pkce": True,
                "use_nonce": True,
                "prompt": "select_account consent",
            },
            AuthProvider.FACEBOOK: {
                "client_id": self.settings.FACEBOOK_APP_ID,
                "client_secret": self.settings.FACEBOOK_APP_SECRET,
                "authorize_url": f"https://www.facebook.com/{meta_ver}/dialog/oauth",
                "token_url": f"https://graph.facebook.com/{meta_ver}/oauth/access_token",
                "userinfo_url": f"https://graph.facebook.com/{meta_ver}/me?fields=id,name,email,picture",
                "scope": "public_profile,email",
                "redirect_uri": default_callback,
                "use_pkce": False,
                "use_nonce": False,
            },
            AuthProvider.LINKEDIN: {
                "client_id": self.settings.LINKEDIN_CLIENT_ID,
                "client_secret": self.settings.LINKEDIN_CLIENT_SECRET,
                "authorize_url": "https://www.linkedin.com/oauth/v2/authorization",
                "token_url": "https://www.linkedin.com/oauth/v2/accessToken",
                "userinfo_url": "https://api.linkedin.com/v2/userinfo",
                "scope": "openid profile email",
                "redirect_uri": default_callback,
                "use_pkce": False,
                "use_nonce": False,
            },
            AuthProvider.X: {
                "client_id": self.settings.X_CLIENT_ID,
                "client_secret": self.settings.X_CLIENT_SECRET,
                "authorize_url": "https://x.com/i/oauth2/authorize",
                "token_url": "https://api.x.com/2/oauth2/token",
                "userinfo_url": "https://api.x.com/2/users/me?user.fields=id,name,username,profile_image_url",
                "scope": "users.read tweet.read",
                "redirect_uri": default_callback,
                "use_pkce": True,
                "use_nonce": False,
            },
        }
        cfg = configs.get(provider)
        if cfg is None:
            raise ValidationException(message=f"Unsupported social login provider: {provider}")
        if is_placeholder_value(cfg["client_id"]) or is_placeholder_value(cfg["client_secret"]):
            raise ExternalProviderException(
                message=f"Social login provider '{provider.value}' is not configured.",
                code=ErrorCode.PROVIDER_UNCONFIGURED,
                status_code=503,
            )
        try:
            cfg["redirect_uri"] = validate_redirect_uri(
                str(cfg["redirect_uri"]),
                field_name=f"{provider.value.upper()}_REDIRECT_URI",
                is_production=self.settings.is_production,
            )
        except ValueError as exc:
            raise ExternalProviderException(
                message=f"Social login provider '{provider.value}' has an invalid redirect URI: {exc}",
                code=ErrorCode.PROVIDER_UNCONFIGURED,
                status_code=503,
            ) from exc
        return cfg

    async def initiate_social_login(
        self,
        provider: AuthProvider,
        *,
        browser_bind_token: str | None = None,
        redirect_to_frontend: bool = False,
        frontend_origin: str | None = None,
        redirect_uri_override: str | None = None,
    ) -> str:
        cfg = self._get_login_oauth_config(
            provider,
            redirect_uri_override=redirect_uri_override,
        )
        state = generate_opaque_token(32)
        code_verifier, code_challenge = generate_pkce_pair()
        nonce = generate_opaque_token(24) if cfg.get("use_nonce") else None

        state_dict: dict[str, Any] = {
            "provider": provider.value,
            "code_verifier": code_verifier,
            "nonce": nonce,
            "operation": "website_login",
            "redirect_uri": cfg["redirect_uri"],
            "redirect_to_frontend": redirect_to_frontend,
            "frontend_origin": frontend_origin,
        }
        if browser_bind_token:
            state_dict["browser_bind_hash"] = hash_token(browser_bind_token)

        state_payload = json.dumps(state_dict)
        try:
            await self.redis_mgr.get_async_client().set(f"oauth:login:{state}", state_payload, ex=600)
        except RedisError as exc:
            raise ExternalProviderException(
                message="Session state store is temporarily unavailable. Verify Redis connectivity.",
                code=ErrorCode.PROVIDER_ERROR,
                status_code=503,
            ) from exc

        params: dict[str, str] = {
            "client_id": cfg["client_id"],
            "redirect_uri": cfg["redirect_uri"],
            "response_type": "code",
            "scope": cfg["scope"],
            "state": state,
        }
        if cfg["use_pkce"]:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"
        if nonce:
            params["nonce"] = nonce
        if cfg.get("prompt"):
            params["prompt"] = str(cfg["prompt"])
        return f"{cfg['authorize_url']}?{urlencode(params)}"

    async def peek_social_login_context(self, state: str | None) -> tuple[bool, str | None]:
        """Inspect OAuth state redirect preference and validated frontend origin without consuming state."""
        if not state:
            return False, None
        try:
            raw_state = await self.redis_mgr.get_async_client().get(f"oauth:login:{state}")
        except RedisError:
            return False, None
        if not raw_state:
            return False, None
        try:
            parsed = json.loads(raw_state)
        except (TypeError, ValueError):
            return False, None
        origin = parsed.get("frontend_origin")
        return bool(parsed.get("redirect_to_frontend", False)), (str(origin) if origin else None)

    async def peek_social_login_redirect(self, state: str | None) -> bool:
        """Inspect OAuth state redirect preference without consuming the single-use state."""
        redirect_flag, _ = await self.peek_social_login_context(state)
        return redirect_flag

    @staticmethod
    def _verify_google_id_token_sync(
        raw_id_token: str, *, client_id: str, expected_nonce: str | None
    ) -> dict[str, Any]:
        """Cryptographically verify Google OIDC ID token, issuer, audience, expiry, and nonce."""
        try:
            claims = google_id_token.verify_oauth2_token(
                raw_id_token,
                google_auth_requests.Request(),
                client_id,
            )
        except google_auth_exceptions.TransportError as exc:
            raise ExternalProviderException(
                message="Unable to verify Google ID token signing keys.",
                code=ErrorCode.PROVIDER_ERROR,
                status_code=502,
            ) from exc
        except Exception as exc:
            raise UnauthorizedException(
                message="Google ID token validation failed.",
                code=ErrorCode.TOKEN_INVALID,
            ) from exc

        issuer = str(claims.get("iss", ""))
        if issuer not in ("https://accounts.google.com", "accounts.google.com"):
            raise UnauthorizedException(
                message="Invalid Google ID token issuer.",
                code=ErrorCode.TOKEN_INVALID,
            )

        if not str(claims.get("sub", "")).strip():
            raise UnauthorizedException(
                message="Google ID token missing subject identifier.",
                code=ErrorCode.TOKEN_INVALID,
            )

        if expected_nonce:
            token_nonce = str(claims.get("nonce", ""))
            if not token_nonce or not secrets.compare_digest(token_nonce, expected_nonce):
                raise UnauthorizedException(
                    message="Google ID token nonce mismatch.",
                    code=ErrorCode.OAUTH_STATE_INVALID,
                )

        return dict(claims)

    async def create_dev_login_code(self, result: AuthSessionResult) -> str:
        """Issue short-lived single-use login code for Swagger testing in non-production."""
        if self.settings.is_production:
            raise ValidationException(
                message="Development login code exchange is disabled in production."
            )
        code = generate_opaque_token(32)
        payload = json.dumps(result.model_dump(mode="json"))
        try:
            await self.redis_mgr.get_async_client().set(
                f"oauth:dev_login_code:{code}", payload, ex=120
            )
        except RedisError as exc:
            raise ExternalProviderException(
                message="Temporary login code store is unavailable. Verify Redis connectivity.",
                code=ErrorCode.PROVIDER_ERROR,
                status_code=503,
            ) from exc
        return code

    async def exchange_dev_login_code(self, login_code: str) -> AuthSessionResult:
        """Atomically consume single-use dev login code to return session tokens in Swagger."""
        if self.settings.is_production:
            raise ValidationException(
                message="Development login code exchange is disabled in production."
            )
        try:
            raw = await self.redis_mgr.get_async_client().eval(
                _CONSUME_REDIS_KEY_LUA, 1, f"oauth:dev_login_code:{login_code}"
            )
        except RedisError as exc:
            raise ExternalProviderException(
                message="Temporary login code store is unavailable. Verify Redis connectivity.",
                code=ErrorCode.PROVIDER_ERROR,
                status_code=503,
            ) from exc
        if not raw:
            raise UnauthorizedException(
                message="Login code is invalid, expired, or already used.",
                code=ErrorCode.TOKEN_INVALID,
            )
        return AuthSessionResult.model_validate(json.loads(raw))

    async def handle_social_login_callback(
        self,
        *,
        provider: AuthProvider,
        code: str | None,
        state: str | None,
        error: str | None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        browser_bind_token: str | None = None,
    ) -> AuthSessionResult:
        if error:
            safe_error = _sanitize_oauth_error_code(error).lower()
            error_messages = {
                "access_denied": f"{provider.value.title()} login was cancelled or access was denied.",
                "redirect_uri_mismatch": "OAuth redirect_uri_mismatch reported by provider.",
                "invalid_request": "Invalid OAuth authorization request reported by provider.",
            }
            raise UnauthorizedException(
                message=error_messages.get(safe_error, f"Social login failed: {safe_error}"),
                code=ErrorCode.OAUTH_STATE_INVALID,
                details={"provider_error": safe_error},
            )
        if not code or not state:
            raise UnauthorizedException(
                message="Missing OAuth authorization code or state.",
                code=ErrorCode.OAUTH_STATE_INVALID,
            )

        try:
            raw_state = await self.redis_mgr.get_async_client().eval(
                _CONSUME_REDIS_KEY_LUA, 1, f"oauth:login:{state}"
            )
        except RedisError as exc:
            raise ExternalProviderException(
                message="Session state store is temporarily unavailable. Verify Redis connectivity.",
                code=ErrorCode.PROVIDER_ERROR,
                status_code=503,
            ) from exc

        if not raw_state:
            raise UnauthorizedException(
                message="OAuth state is invalid, expired, or already used.",
                code=ErrorCode.OAUTH_STATE_INVALID,
            )
        state_data = json.loads(raw_state)
        operation = state_data.get("operation")
        if (
            state_data.get("provider") != provider.value
            or operation not in ("website_login", "2fa_reauth")
        ):
            raise UnauthorizedException(
                message="OAuth state provider mismatch.",
                code=ErrorCode.OAUTH_STATE_INVALID,
            )

        expected_bind_hash = state_data.get("browser_bind_hash")
        if expected_bind_hash:
            if not browser_bind_token or not secrets.compare_digest(
                hash_token(browser_bind_token), str(expected_bind_hash)
            ):
                raise UnauthorizedException(
                    message=(
                        "OAuth session binding mismatch. Start login again from the same browser session."
                    ),
                    code=ErrorCode.OAUTH_STATE_INVALID,
                )

        cfg = self._get_login_oauth_config(provider)
        profile = await self._exchange_and_fetch_login_profile(
            provider=provider,
            cfg=cfg,
            code=code,
            code_verifier=state_data["code_verifier"],
            expected_nonce=state_data.get("nonce"),
            expected_redirect_uri=state_data.get("redirect_uri"),
        )

        provider_user_id = str(profile["provider_user_id"])

        if operation == "2fa_reauth":
            expected_user_id = str(state_data.get("user_id") or "")
            expected_session_id = str(state_data.get("session_id") or "")
            identity = await self.identities.find_by_provider(provider.value, provider_user_id)
            if identity is None or str(identity.get("user_id")) != expected_user_id:
                raise UnauthorizedException(
                    message="Selected Google account does not match the signed-in SocialSphere account.",
                    code=ErrorCode.UNAUTHORIZED,
                )
            reauth_token = generate_opaque_token(32)
            try:
                await self.redis_mgr.get_async_client().set(
                    f"reauth:2fa:{hash_token(reauth_token)}",
                    json.dumps({"user_id": expected_user_id, "session_id": expected_session_id}),
                    ex=300,
                )
            except RedisError as exc:
                raise ExternalProviderException(
                    message="Reauthentication state store is temporarily unavailable.",
                    code=ErrorCode.PROVIDER_ERROR,
                    status_code=503,
                ) from exc
            return AuthSessionResult(
                is_authenticated=False,
                is_verified=True,
                verification_required=False,
                show_verification_popup=False,
                reauth_token=reauth_token,
                method="google_reauth",
            )

        email = profile.get("email")
        email_verified = bool(profile.get("email_verified", False))

        try:
            identity = await self.identities.find_by_provider(provider.value, provider_user_id)
            user: dict[str, Any] | None = None
            if identity is not None:
                user = await self.users.find_safe_by_id(identity["user_id"])
                if user is None:
                    # Clean orphaned identity if the user document was removed manually
                    await self.db[Collections.AUTH_IDENTITIES].delete_one({"_id": identity["_id"]})
                    identity = None
                elif user.get("status") != UserStatus.ACTIVE:
                    raise UnauthorizedException(message="Associated account is inactive.")

            if identity is not None and user is not None:

                now = utc_now()
                user_updates: dict[str, Any] = {"updated_at": now}
                if not bool(user.get("two_factor_enabled", False)):
                    user_updates["last_login_at"] = now
                if (
                    email
                    and email_verified
                    and not user.get("is_verified")
                    and normalize_email(email) == user.get("email_normalized")
                ):
                    user_updates["is_verified"] = True
                    user_updates["verified_at"] = now
                    user_updates["requires_email_completion"] = False

                updated_user = await self.db[Collections.USERS].find_one_and_update(
                    {"_id": user["_id"]},
                    {"$set": user_updates},
                    projection={"password_hash": 0},
                    return_document=ReturnDocument.AFTER,
                )
                effective_user = updated_user or user
                await self.db[Collections.AUTH_IDENTITIES].update_one(
                    {"_id": identity["_id"]},
                    {
                        "$set": {
                            "email_verified": bool(email_verified or identity.get("email_verified")),
                            "updated_at": now,
                        }
                    },
                )
                if bool(effective_user.get("two_factor_enabled", False)):
                    challenge = await self._create_and_send_otp_challenge(
                        user=effective_user,
                        purpose=OtpPurpose.LOGIN_2FA,
                        metadata={"auth_provider": provider.value},
                    )
                    await self.audit_logs.record(
                        actor_id=effective_user["_id"],
                        actor_role=str(effective_user.get("role")),
                        action="auth.social_login_2fa_challenged",
                        target_type="user",
                        target_id=str(effective_user["_id"]),
                        ip_address=ip_address,
                        details={"provider": provider.value, "challenge_id": challenge.challenge_id},
                    )
                    return AuthSessionResult(
                        is_authenticated=False,
                        is_verified=bool(effective_user.get("is_verified", False)),
                        verification_required=not bool(effective_user.get("is_verified", False)),
                        show_verification_popup=False,
                        requires_2fa=True,
                        challenge_id=challenge.challenge_id,
                        masked_email=challenge.masked_email,
                        expires_in=challenge.expires_in,
                        resend_after=challenge.resend_after,
                        method=challenge.method,
                        user=None,
                    )

                await self.activity_logs.record(
                    user_id=effective_user["_id"],
                    action="auth.social_login",
                    resource_type="user",
                    resource_id=str(effective_user["_id"]),
                    metadata={"provider": provider.value},
                    ip_address=ip_address,
                )
                return await self._issue_session_tokens(
                    user=effective_user,
                    auth_provider=provider,
                    ip_address=ip_address,
                    user_agent=user_agent,
                )

            # Do not silently auto-merge existing email accounts
            if email:
                email_norm = normalize_email(email)
                existing_email_user = await self.users.find_by_email(email_norm)
                if existing_email_user is not None:
                    raise ConflictException(
                        message=(
                            "An account with this email already exists. Please log in with your "
                            "existing credentials before linking a new login provider."
                        ),
                        code=ErrorCode.CONFLICT,
                    )

            # Create a new user account for this social login identity
            requires_email_completion = not bool(email and email_verified)
            assigned_email = (
                email if email else f"{provider.value}_{provider_user_id}@unverified.local"
            )
            email_norm = normalize_email(assigned_email)
            now = utc_now()

            user_doc = await self.users.insert_one(
                {
                    "name": profile.get("name") or f"{provider.value.title()} User",
                    "email": assigned_email,
                    "email_normalized": email_norm,
                    "password_hash": None,
                    "role": UserRole.USER,
                    "status": UserStatus.ACTIVE,
                    "is_verified": bool(email and email_verified),
                    "verified_at": now if (email and email_verified) else None,
                    "requires_email_completion": requires_email_completion,
                    "avatar_url": profile.get("avatar_url"),
                    "timezone": DEFAULT_TIMEZONE,
                    "language": "en",
                    "failed_login_attempts": 0,
                    "locked_until": None,
                    "last_login_at": now,
                }
            )
            await self.identities.insert_one(
                {
                    "user_id": user_doc["_id"],
                    "provider": provider.value,
                    "provider_user_id": provider_user_id,
                    "email": email_norm if email else None,
                    "email_verified": email_verified,
                    "profile_data": {
                        "name": profile.get("name"),
                        "avatar_url": profile.get("avatar_url"),
                    },
                }
            )
            await self.user_settings.get_or_create(user_doc["_id"])
            await self.activity_logs.record(
                user_id=user_doc["_id"],
                action="auth.social_register",
                resource_type="user",
                resource_id=str(user_doc["_id"]),
                metadata={"provider": provider.value},
                ip_address=ip_address,
            )

            return await self._issue_session_tokens(
                user=user_doc,
                auth_provider=provider,
                ip_address=ip_address,
                user_agent=user_agent,
            )
        except PyMongoError as exc:
            raise ExternalProviderException(
                message="Authentication database is temporarily unavailable.",
                code=ErrorCode.INTERNAL_ERROR,
                status_code=503,
            ) from exc

    async def _exchange_and_fetch_login_profile(
        self,
        *,
        provider: AuthProvider,
        cfg: dict[str, Any],
        code: str,
        code_verifier: str,
        expected_nonce: str | None = None,
        expected_redirect_uri: str | None = None,
    ) -> dict[str, Any]:
        redirect_uri = str(expected_redirect_uri or cfg["redirect_uri"])
        token_data: dict[str, str] = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": cfg["client_id"],
        }
        auth: tuple[str, str] | None = None
        if provider == AuthProvider.X:
            token_data["code_verifier"] = code_verifier
            auth = (cfg["client_id"], cfg["client_secret"])
        else:
            token_data["client_secret"] = cfg["client_secret"]
            if cfg["use_pkce"]:
                token_data["code_verifier"] = code_verifier

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                if auth is not None:
                    token_resp = await client.post(
                        cfg["token_url"],
                        data=token_data,
                        auth=auth,
                        headers={"Accept": "application/json"},
                    )
                else:
                    token_resp = await client.post(
                        cfg["token_url"],
                        data=token_data,
                        headers={"Accept": "application/json"},
                    )
                if token_resp.status_code >= 400:
                    try:
                        err_json = token_resp.json()
                    except ValueError:
                        err_json = {}
                    raw_err = err_json.get("error") if isinstance(err_json, dict) else None
                    raw_desc = (
                        err_json.get("error_description") if isinstance(err_json, dict) else None
                    )
                    msg, http_status, details = _map_oauth_token_error(
                        provider, token_resp.status_code, raw_err, raw_desc
                    )
                    raise ExternalProviderException(
                        message=msg,
                        status_code=http_status,
                        details=details,
                    )
                tokens = token_resp.json()
                access_token = tokens.get("access_token")
                if not access_token:
                    raise ExternalProviderException(
                        message=f"Provider {provider.value} did not return an access token."
                    )

                if provider == AuthProvider.GOOGLE:
                    raw_id_token = tokens.get("id_token")
                    if not raw_id_token:
                        raise UnauthorizedException(
                            message="Google did not return an OpenID Connect id_token.",
                            code=ErrorCode.TOKEN_INVALID,
                        )
                    id_claims = await asyncio.to_thread(
                        self._verify_google_id_token_sync,
                        str(raw_id_token),
                        client_id=cfg["client_id"],
                        expected_nonce=expected_nonce,
                    )
                    return {
                        "provider_user_id": str(id_claims["sub"]),
                        "email": id_claims.get("email"),
                        "email_verified": bool(id_claims.get("email_verified", False)),
                        "name": id_claims.get("name"),
                        "avatar_url": id_claims.get("picture"),
                    }

                profile_resp = await client.get(
                    cfg["userinfo_url"],
                    headers={"Authorization": f"Bearer {access_token}"},
                )
                if profile_resp.status_code >= 400:
                    raise ExternalProviderException(
                        message=f"Failed to fetch profile from {provider.value}."
                    )
                raw = profile_resp.json()
        except httpx.RequestError as exc:
            raise ExternalProviderException(
                message=f"Could not communicate with {provider.value} OAuth service.",
                code=ErrorCode.PROVIDER_ERROR,
                status_code=502,
            ) from exc

        if provider == AuthProvider.FACEBOOK:
            pic = raw.get("picture", {}).get("data", {}).get("url")
            return {
                "provider_user_id": raw["id"],
                "email": raw.get("email"),
                # Facebook email may not be verified or may be omitted
                "email_verified": False,
                "name": raw.get("name"),
                "avatar_url": pic,
            }
        if provider == AuthProvider.LINKEDIN:
            return {
                "provider_user_id": raw["sub"],
                "email": raw.get("email"),
                "email_verified": bool(raw.get("email_verified", False)),
                "name": raw.get("name"),
                "avatar_url": raw.get("picture"),
            }
        # X
        data = raw.get("data", raw)
        return {
            "provider_user_id": data["id"],
            "email": None,
            "email_verified": False,
            "name": data.get("name") or data.get("username"),
            "avatar_url": data.get("profile_image_url"),
        }

    async def complete_social_email(self, user: dict[str, Any], email: str) -> UserPublic:
        email_norm = normalize_email(email)
        existing = await self.users.find_by_email(email_norm)
        if existing is not None and str(existing["_id"]) != str(user["_id"]):
            raise ConflictException(message="This email address is already in use.")

        now = utc_now()
        updated = await self.db[Collections.USERS].find_one_and_update(
            {"_id": user["_id"]},
            {
                "$set": {
                    "email": email.strip(),
                    "email_normalized": email_norm,
                    "is_verified": False,
                    "verified_at": None,
                    "requires_email_completion": False,
                    "updated_at": now,
                }
            },
            projection={"password_hash": 0},
            return_document=ReturnDocument.AFTER,
        )
        assert updated is not None
        return _user_doc_to_public(updated)

    def set_auth_cookies(
        self, response: Any, result: AuthSessionResult, *, request: Any | None = None
    ) -> None:
        secure_flag = bool(self.settings.COOKIE_SECURE or is_https_request(request))
        cookie_domain = self.settings.resolve_cookie_domain(request)
        if result.access_token:
            response.set_cookie(
                key=self.settings.ACCESS_COOKIE_NAME,
                value=result.access_token,
                httponly=True,
                secure=secure_flag,
                samesite=self.settings.COOKIE_SAMESITE,
                domain=cookie_domain,
                max_age=self.settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
                path="/",
            )
        if result.refresh_token:
            response.set_cookie(
                key=self.settings.REFRESH_COOKIE_NAME,
                value=result.refresh_token,
                httponly=True,
                secure=secure_flag,
                samesite=self.settings.COOKIE_SAMESITE,
                domain=cookie_domain,
                max_age=self.settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
                path=f"{self.settings.API_PREFIX}/auth",
            )
        if result.csrf_token:
            response.set_cookie(
                key=self.settings.CSRF_COOKIE_NAME,
                value=result.csrf_token,
                httponly=False,
                secure=secure_flag,
                samesite=self.settings.COOKIE_SAMESITE,
                domain=cookie_domain,
                max_age=self.settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
                path="/",
            )

    def clear_auth_cookies(self, response: Any, *, request: Any | None = None) -> None:
        cookie_domain = self.settings.resolve_cookie_domain(request)
        for dom in dict.fromkeys([cookie_domain, None]):
            response.delete_cookie(self.settings.ACCESS_COOKIE_NAME, domain=dom, path="/")
            response.delete_cookie(
                self.settings.REFRESH_COOKIE_NAME,
                domain=dom,
                path=f"{self.settings.API_PREFIX}/auth",
            )
            response.delete_cookie(self.settings.CSRF_COOKIE_NAME, domain=dom, path="/")
