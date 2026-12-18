import json
from typing import Any

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase

from app.core.capabilities import build_account_capabilities, parse_oauth_scopes
from app.core.config import Settings, get_settings
from app.core.constants import PLATFORM_CAPABILITIES, ErrorCode
from app.core.database import Collections, to_object_id
from app.core.exceptions import (
    ConflictException,
    ExternalProviderException,
    NotFoundException,
    UnauthorizedException,
    ValidationException,
)
from app.core.logging import get_logger
from app.core.permissions import assert_resource_owner
from app.core.redis import RedisManager
from app.core.security import generate_opaque_token, generate_pkce_pair
from app.enums.post import AnalyticsSyncStatus, PublicationStatus, PublishJobStatus
from app.enums.social import AccountType, ConnectionStatus, SocialPlatform
from app.integrations.instagram.adapter import InstagramAdapter, build_instagram_capabilities
from app.integrations.registry import get_social_adapter, list_all_adapters
from app.repositories.misc_repository import ActivityLogRepository, AuditLogRepository
from app.repositories.social_repository import OAuthConnectionRepository, SocialAccountRepository
from app.repositories.user_repository import SessionRepository
from app.schemas.social import (
    AvailableAccountCandidate,
    ProviderInfoOut,
    SocialAccountOut,
)
from app.services.token_service import TokenService
from app.utils.time import utc_now

logger = get_logger(__name__)

_CONSUME_LUA = """
local val = redis.call("get", KEYS[1])
if val then
    redis.call("del", KEYS[1])
end
return val
"""


def _validate_safe_redirect_path(path: str | None) -> str:
    if not path:
        return "/connections"
    cleaned = path.strip()
    if not cleaned.startswith("/") or cleaned.startswith("//") or "\\" in cleaned:
        raise ValidationException(
            message="Invalid redirect_path; must be a relative frontend path."
        )
    return cleaned


def _account_doc_to_out(
    doc: dict[str, Any],
    *,
    api_version: str = "v22.0",
    settings: Settings | None = None,
) -> SocialAccountOut:
    platform = SocialPlatform(doc["platform"])
    ig_caps = (
        build_instagram_capabilities(doc, api_version=api_version)
        if platform == SocialPlatform.INSTAGRAM
        else None
    )
    acct_caps = build_account_capabilities(doc, settings=settings)
    return SocialAccountOut(
        id=str(doc["_id"]),
        platform=platform,
        account_type=AccountType(doc["account_type"]),
        platform_account_id=doc["platform_account_id"],
        username=doc["username"],
        display_name=doc["display_name"],
        profile_image_url=doc.get("profile_image_url"),
        status=ConnectionStatus(doc["status"]),
        capabilities=doc.get("capabilities", {}),
        instagram_capabilities=ig_caps,
        account_capabilities=acct_caps,
        scopes=doc.get("scopes", []),
        token_expires_at=doc.get("token_expires_at"),
        last_validated_at=doc.get("last_validated_at"),
        last_error=doc.get("last_error"),
        created_at=doc["created_at"],
        updated_at=doc["updated_at"],
    )


class OAuthConnectionService:
    """Handles social publishing OAuth flows, account selection, validation, and disconnect."""

    def __init__(
        self,
        db: AsyncDatabase,
        redis_mgr: RedisManager,
        settings: Settings | None = None,
    ) -> None:
        self.db = db
        self.redis_mgr = redis_mgr
        self.settings = settings or get_settings()
        self.accounts = SocialAccountRepository(db)
        self.oauth_conns = OAuthConnectionRepository(db)
        self.sessions = SessionRepository(db)
        self.activity_logs = ActivityLogRepository(db)
        self.audit_logs = AuditLogRepository(db)
        self.token_service = TokenService(redis_mgr=redis_mgr, settings=self.settings)

    def _get_callback_url(self, provider: SocialPlatform) -> str:
        if provider == SocialPlatform.TELEGRAM:
            return ""
        if provider == SocialPlatform.YOUTUBE and self.settings.YOUTUBE_REDIRECT_URI:
            return self.settings.YOUTUBE_REDIRECT_URI
        if provider == SocialPlatform.X and self.settings.X_REDIRECT_URI:
            return self.settings.X_REDIRECT_URI
        if provider == SocialPlatform.PINTEREST and self.settings.PINTEREST_REDIRECT_URI:
            return self.settings.PINTEREST_REDIRECT_URI
        if provider == SocialPlatform.FACEBOOK and self.settings.FACEBOOK_REDIRECT_URI:
            return self.settings.FACEBOOK_REDIRECT_URI
        if provider == SocialPlatform.INSTAGRAM and self.settings.INSTAGRAM_REDIRECT_URI:
            return self.settings.INSTAGRAM_REDIRECT_URI
        if provider == SocialPlatform.LINKEDIN and self.settings.LINKEDIN_REDIRECT_URI:
            return self.settings.LINKEDIN_REDIRECT_URI
        if provider == SocialPlatform.WHATSAPP and self.settings.WHATSAPP_REDIRECT_URI:
            return self.settings.WHATSAPP_REDIRECT_URI
        return (
            f"{self.settings.BACKEND_URL.rstrip('/')}{self.settings.API_PREFIX}"
            f"/connections/{provider.value}/callback"
        )

    def _availability_status(self, provider: SocialPlatform, configured: bool) -> str:
        if configured:
            if (
                provider == SocialPlatform.WHATSAPP
                and not self.settings.whatsapp_oauth_configured
                and self.settings.whatsapp_cloud_api_configured
            ):
                return "cloud_api_configured"
            return "configured"
        if provider == SocialPlatform.PINTEREST:
            return "trial_access_pending"
        if provider == SocialPlatform.FACEBOOK:
            return "verification_pending"
        if provider in (SocialPlatform.INSTAGRAM, SocialPlatform.WHATSAPP, SocialPlatform.LINKEDIN):
            return "setup_pending"
        return "missing_client_secret"

    def list_providers(self) -> list[ProviderInfoOut]:
        out: list[ProviderInfoOut] = []
        for adapter in list_all_adapters(settings=self.settings):
            caps = adapter.capabilities
            configured = adapter.is_configured()
            out.append(
                ProviderInfoOut(
                    platform=caps.platform,
                    display_name=caps.display_name,
                    configured=configured,
                    availability_status=self._availability_status(caps.platform, configured),
                    redirect_uri=(
                        None
                        if caps.platform == SocialPlatform.TELEGRAM
                        else self._get_callback_url(caps.platform)
                    ),
                    max_text_length=caps.max_text_length,
                    max_title_length=caps.max_title_length,
                    max_hashtags=caps.max_hashtags,
                    supports_text_only=caps.supports_text_only,
                    supports_image=caps.supports_image,
                    supports_video=caps.supports_video,
                    max_images=caps.max_images,
                    max_videos=caps.max_videos,
                    supported_account_types=list(caps.supported_account_types),
                    supports_analytics=caps.supports_analytics,
                    unsupported_notes=list(caps.unsupported_notes),
                )
            )
        return out

    async def _repair_linkedin_account_if_needed(
        self,
        user_id: ObjectId,
        doc: dict[str, Any],
        *,
        live_userinfo: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Repair legacy LinkedIn accounts with comma-joined scopes, email handles, or wrong account types."""
        if doc.get("platform") != SocialPlatform.LINKEDIN.value:
            return doc

        from app.integrations.linkedin.adapter import LinkedInAdapter

        updates: dict[str, Any] = {}
        norm_scopes = parse_oauth_scopes(doc.get("scopes"))
        if norm_scopes and norm_scopes != list(doc.get("scopes") or []):
            updates["scopes"] = norm_scopes

        pid = str(doc.get("platform_account_id") or "").strip()
        acct_type = str(doc.get("account_type") or "")
        meta = dict(doc.get("metadata") or {})
        username = str(doc.get("username") or "").strip()
        display_name = str(doc.get("display_name") or "").strip()

        sub = str((live_userinfo or {}).get("sub") or meta.get("sub") or "").strip()
        if live_userinfo:
            if live_userinfo.get("sub"):
                meta["sub"] = str(live_userinfo["sub"]).strip()
            if live_userinfo.get("name"):
                display_name = str(live_userinfo["name"]).strip()
                updates["display_name"] = display_name
            if live_userinfo.get("picture"):
                updates["profile_image_url"] = str(live_userinfo["picture"])
            if live_userinfo.get("email"):
                meta["email"] = str(live_userinfo["email"]).strip()

        is_explicit_org = pid.startswith("urn:li:organization:")
        if not is_explicit_org:
            if sub:
                expected_pid = f"urn:li:person:{sub}"
                if pid != expected_pid:
                    pid = expected_pid
                    updates["platform_account_id"] = expected_pid
            elif pid and "@" not in pid and not pid.startswith("urn:li:person:"):
                expected_pid = f"urn:li:person:{pid}"
                pid = expected_pid
                updates["platform_account_id"] = expected_pid

        if pid.startswith("urn:li:person:") and acct_type != AccountType.LINKEDIN_PERSON.value:
            updates["account_type"] = AccountType.LINKEDIN_PERSON.value
        elif pid.startswith("urn:li:organization:") and acct_type != AccountType.LINKEDIN_ORGANIZATION.value:
            updates["account_type"] = AccountType.LINKEDIN_ORGANIZATION.value

        if "@" in username and not pid.startswith("urn:li:organization:"):
            member_id = pid.split(":")[-1] if pid.startswith("urn:li:person:") else (sub or "profile")
            updates["username"] = LinkedInAdapter.safe_member_handle(
                {"name": display_name, **meta}, member_id
            )

        if meta != dict(doc.get("metadata") or {}):
            updates["metadata"] = meta

        if updates:
            updates["updated_at"] = utc_now()
            repaired = await self.accounts.update_owned_by_id(doc["_id"], user_id, updates)
            if "scopes" in updates:
                await self.oauth_conns.col.update_one(
                    {"user_id": user_id, "social_account_id": doc["_id"], "revoked_at": None},
                    {"$set": {"scopes": updates["scopes"], "updated_at": updates["updated_at"]}},
                )
            if repaired is not None:
                return repaired
        return doc

    async def list_connections(
        self,
        user_id: ObjectId,
        *,
        platform: SocialPlatform | None = None,
        status: ConnectionStatus | None = None,
    ) -> list[SocialAccountOut]:
        docs = await self.accounts.list_for_user(
            user_id,
            platform=platform.value if platform else None,
            status=status.value if status else None,
        )
        ver = self.settings.META_GRAPH_VERSION or "v22.0"
        repaired_docs = [await self._repair_linkedin_account_if_needed(user_id, doc) for doc in docs]
        return [
            _account_doc_to_out(doc, api_version=ver, settings=self.settings)
            for doc in repaired_docs
        ]

    async def get_connection(self, user_id: ObjectId, account_id: str) -> SocialAccountOut:
        doc = await self.accounts.find_owned_by_id(account_id, user_id)
        checked = assert_resource_owner(
            doc, user_id, not_found_message="Connected account not found."
        )
        checked = await self._repair_linkedin_account_if_needed(user_id, checked)
        ver = self.settings.META_GRAPH_VERSION or "v22.0"
        return _account_doc_to_out(checked, api_version=ver, settings=self.settings)

    async def initiate_connection(
        self,
        *,
        user_id: ObjectId,
        session_id: str,
        provider: SocialPlatform,
        redirect_path: str | None = None,
        redirect_to_frontend: bool = False,
        reconnect_account_id: str | None = None,
        frontend_origin: str | None = None,
        redirect_uri_override: str | None = None,
    ) -> str:
        adapter = get_social_adapter(provider, settings=self.settings)
        adapter.ensure_configured()

        safe_redirect = _validate_safe_redirect_path(redirect_path)
        state = generate_opaque_token(32)
        code_verifier, code_challenge = generate_pkce_pair()
        callback_url = redirect_uri_override or self._get_callback_url(provider)

        payload = {
            "user_id": str(user_id),
            "session_id": session_id,
            "provider": provider.value,
            "operation": "reconnect" if reconnect_account_id else "connect",
            "reconnect_account_id": reconnect_account_id,
            "code_verifier": code_verifier,
            "redirect_path": safe_redirect,
            "redirect_to_frontend": redirect_to_frontend,
            "redirect_uri": callback_url,
            "frontend_origin": frontend_origin,
        }
        await self.redis_mgr.get_async_client().set(
            f"oauth:connect:{state}", json.dumps(payload), ex=600
        )

        if isinstance(adapter, InstagramAdapter) and reconnect_account_id:
            return adapter.get_authorization_url(
                state=state,
                redirect_uri=callback_url,
                code_challenge=code_challenge,
                auth_type="rerequest",
            )
        return adapter.get_authorization_url(
            state=state,
            redirect_uri=callback_url,
            code_challenge=code_challenge,
        )

    async def peek_connection_context(self, state: str | None) -> tuple[bool, str, str | None]:
        """Inspect OAuth connect state redirect preference, path, and frontend origin without consuming it."""
        if not state:
            return False, "/connections", None
        try:
            raw = await self.redis_mgr.get_async_client().get(f"oauth:connect:{state}")
            if not raw:
                return False, "/connections", None
            data = json.loads(raw)
            origin = data.get("frontend_origin")
            return (
                bool(data.get("redirect_to_frontend")),
                str(data.get("redirect_path") or "/connections"),
                str(origin) if origin else None,
            )
        except Exception:
            return False, "/connections", None

    async def peek_connection_redirect(self, state: str | None) -> tuple[bool, str]:
        """Inspect OAuth connect state without consuming it to preserve frontend error redirects."""
        redirect_flag, path, _ = await self.peek_connection_context(state)
        return redirect_flag, path

    async def handle_callback(
        self,
        *,
        provider: SocialPlatform,
        code: str | None,
        state: str | None,
        error: str | None,
        current_session_id: str | None = None,
    ) -> dict[str, Any]:
        if error:
            raise UnauthorizedException(
                message=f"OAuth authorization was denied or failed: {error}",
                code=ErrorCode.OAUTH_STATE_INVALID,
            )
        if not code or not state:
            raise UnauthorizedException(
                message="Missing OAuth code or state.",
                code=ErrorCode.OAUTH_STATE_INVALID,
            )

        raw = await self.redis_mgr.get_async_client().eval(
            _CONSUME_LUA, 1, f"oauth:connect:{state}"
        )
        if not raw:
            raise UnauthorizedException(
                message="OAuth state is invalid, expired, or already consumed.",
                code=ErrorCode.OAUTH_STATE_INVALID,
            )
        state_data = json.loads(raw)
        if state_data.get("provider") != provider.value:
            raise UnauthorizedException(
                message="OAuth provider mismatch.",
                code=ErrorCode.OAUTH_STATE_INVALID,
            )

        # Verify initiating session is still active
        bound_session_id = str(state_data["session_id"])
        if current_session_id and current_session_id != bound_session_id:
            raise UnauthorizedException(
                message="Session mismatch during OAuth callback.",
                code=ErrorCode.OAUTH_STATE_INVALID,
            )
        active_session = await self.sessions.find_active_by_id(bound_session_id)
        if active_session is None or str(active_session["user_id"]) != state_data["user_id"]:
            raise UnauthorizedException(
                message="Initiating session is no longer active.",
                code=ErrorCode.UNAUTHORIZED,
            )

        user_id = to_object_id(state_data["user_id"], field_name="user_id")
        adapter = get_social_adapter(provider, settings=self.settings)
        callback_url = str(state_data.get("redirect_uri") or self._get_callback_url(provider))
        bundle = await adapter.exchange_authorization_code(
            code=code,
            redirect_uri=callback_url,
            code_verifier=state_data.get("code_verifier"),
        )
        candidates = await adapter.fetch_available_accounts(bundle.access_token)
        if not candidates:
            if provider == SocialPlatform.INSTAGRAM:
                raise NotFoundException(
                    message=(
                        "No assigned Instagram Business or Creator accounts were returned by Meta Unified Login. "
                        "Ensure your Instagram account is a Professional account assigned inside a Meta Business Portfolio."
                    )
                )
            raise NotFoundException(
                message=f"No eligible {adapter.capabilities.display_name} accounts found to connect."
            )

        reconnect_account_id = state_data.get("reconnect_account_id")
        if reconnect_account_id:
            existing_target = await self.accounts.find_owned_by_id(reconnect_account_id, user_id)
            if existing_target is not None:
                matched = [
                    c
                    for c in candidates
                    if c.platform_account_id == existing_target["platform_account_id"]
                ]
                if not matched:
                    raise ValidationException(
                        message=(
                            f"Authorized account does not match connected {adapter.capabilities.display_name} account "
                            f"'@{existing_target.get('username')}'. Sign in with that exact account to reconnect."
                        )
                    )
                candidates = matched

        # Encrypt sensitive tokens before placing candidate state into Redis
        selection_token = generate_opaque_token(32)
        encrypted_bundle = {
            "user_id": str(user_id),
            "provider": provider.value,
            "access_token_encrypted": self.token_service.encrypt_token(bundle.access_token),
            "refresh_token_encrypted": (
                self.token_service.encrypt_token(bundle.refresh_token)
                if bundle.refresh_token
                else None
            ),
            "token_type": bundle.token_type,
            "expires_at": bundle.expires_at.isoformat() if bundle.expires_at else None,
            "refresh_expires_at": (
                bundle.refresh_expires_at.isoformat() if bundle.refresh_expires_at else None
            ),
            "scopes": bundle.scopes,
            "candidates": [
                {
                    "platform_account_id": c.platform_account_id,
                    "account_type": c.account_type.value,
                    "username": c.username,
                    "display_name": c.display_name,
                    "profile_image_url": c.profile_image_url,
                    "page_access_token_encrypted": (
                        self.token_service.encrypt_token(c.page_access_token)
                        if c.page_access_token
                        else None
                    ),
                    "metadata": c.metadata,
                }
                for c in candidates
            ],
        }
        await self.redis_mgr.get_async_client().set(
            f"oauth:select:{selection_token}",
            json.dumps(encrypted_bundle),
            ex=600,
        )

        connected: list[SocialAccountOut] = []
        selection_required = len(candidates) > 1
        if not selection_required:
            connected = await self.select_accounts(
                user_id=user_id,
                provider=provider,
                selection_token=selection_token,
                platform_account_ids=[candidates[0].platform_account_id],
            )

        has_ig_insights: bool | None = None
        if provider == SocialPlatform.INSTAGRAM:
            has_ig_insights = any(
                s in (bundle.scopes or [])
                for s in ("instagram_manage_insights", "instagram_business_manage_insights")
            )

        return {
            "provider": provider.value,
            "selection_required": selection_required,
            "selection_token": selection_token if selection_required else None,
            "granted_scopes": list(bundle.scopes or []),
            "insights_permission_granted": has_ig_insights,
            "available_accounts": [
                AvailableAccountCandidate(
                    platform_account_id=c.platform_account_id,
                    account_type=c.account_type,
                    username=c.username,
                    display_name=c.display_name,
                    profile_image_url=c.profile_image_url,
                    metadata=c.metadata,
                ).model_dump(mode="json")
                for c in candidates
            ],
            "connected_accounts": [a.model_dump(mode="json") for a in connected],
            "redirect_path": state_data.get("redirect_path", "/connections"),
        }

    async def get_available_accounts(
        self,
        *,
        user_id: ObjectId,
        provider: SocialPlatform,
        selection_token: str,
    ) -> list[AvailableAccountCandidate]:
        raw = await self.redis_mgr.get_async_client().get(f"oauth:select:{selection_token}")
        if not raw:
            raise UnauthorizedException(
                message="Account selection session expired or not found.",
                code=ErrorCode.OAUTH_STATE_INVALID,
            )
        data = json.loads(raw)
        if data.get("user_id") != str(user_id) or data.get("provider") != provider.value:
            raise UnauthorizedException(
                message="Account selection token does not belong to this user or provider.",
                code=ErrorCode.FORBIDDEN,
            )
        return [
            AvailableAccountCandidate(
                platform_account_id=c["platform_account_id"],
                account_type=AccountType(c["account_type"]),
                username=c["username"],
                display_name=c["display_name"],
                profile_image_url=c.get("profile_image_url"),
                metadata=c.get("metadata", {}),
            )
            for c in data.get("candidates", [])
        ]

    async def _clear_stale_ig_permission_errors(
        self,
        *,
        user_id: ObjectId,
        social_account_id: ObjectId,
        scopes: list[str],
    ) -> None:
        has_insights = any(
            s in scopes for s in ("instagram_manage_insights", "instagram_business_manage_insights")
        )
        r_client = self.redis_mgr.get_async_client()
        if has_insights:
            await self.db[Collections.ANALYTICS].delete_many(
                {
                    "user_id": user_id,
                    "social_account_id": social_account_id,
                    "supported": False,
                    "data_freshness": {"$in": ["permission_required", "unavailable", "temporarily_failed"]},
                }
            )
            await r_client.delete(f"ig:demographics:{social_account_id}")
        cooldown_keys = [
            k async for k in r_client.scan_iter(match=f"analytics_refresh:{user_id}:*")
        ]
        if cooldown_keys:
            await r_client.delete(*cooldown_keys)

    async def _upsert_connected_candidate(
        self,
        *,
        user_id: ObjectId,
        provider: SocialPlatform,
        platform_account_id: str,
        account_type: AccountType | str,
        username: str,
        display_name: str,
        profile_image_url: str | None,
        metadata: dict[str, Any],
        scopes: list[str],
        access_token_encrypted: str,
        refresh_token_encrypted: str | None = None,
        token_type: str = "Bearer",  # noqa: S107
        token_expires_at: Any = None,
        refresh_expires_at: Any = None,
    ) -> SocialAccountOut:
        caps = PLATFORM_CAPABILITIES[provider]
        cap_dict = {
            "supports_text_only": caps.supports_text_only,
            "supports_image": caps.supports_image,
            "supports_video": caps.supports_video,
            "max_text_length": caps.max_text_length,
            "supports_analytics": caps.supports_analytics,
        }
        now = utc_now()
        acct_type_val = (
            account_type.value if isinstance(account_type, AccountType) else str(account_type)
        )
        effective_meta = dict(metadata or {})
        if provider == SocialPlatform.INSTAGRAM:
            effective_meta.setdefault("auth_method", "unified_login")
            if scopes:
                effective_meta["insights_permission_granted"] = any(
                    s in scopes
                    for s in ("instagram_manage_insights", "instagram_business_manage_insights")
                )

        scopes_clean = parse_oauth_scopes(scopes)
        account_doc = await self.accounts.upsert_account(
            user_id=user_id,
            platform=provider.value,
            platform_account_id=platform_account_id,
            data={
                "account_type": acct_type_val,
                "username": username,
                "display_name": display_name,
                "profile_image_url": profile_image_url,
                "status": ConnectionStatus.CONNECTED,
                "capabilities": cap_dict,
                "scopes": scopes_clean,
                "metadata": effective_meta,
                "token_expires_at": token_expires_at,
                "last_validated_at": now,
                "last_error": None,
            },
        )
        await self.oauth_conns.upsert_tokens(
            user_id=user_id,
            social_account_id=account_doc["_id"],
            platform=provider.value,
            data={
                "access_token_encrypted": access_token_encrypted,
                "refresh_token_encrypted": refresh_token_encrypted,
                "token_type": token_type,
                "scopes": scopes_clean,
                "token_expires_at": token_expires_at,
                "refresh_expires_at": refresh_expires_at,
            },
        )
        if provider == SocialPlatform.INSTAGRAM:
            await self._clear_stale_ig_permission_errors(
                user_id=user_id,
                social_account_id=account_doc["_id"],
                scopes=scopes,
            )
        # Reconnecting restores live sync on preserved history records without creating duplicates
        await self.db[Collections.PUBLISH_JOBS].update_many(
            {
                "user_id": user_id,
                "social_account_id": account_doc["_id"],
                "status": PublishJobStatus.PUBLISHED.value,
                "publication_status": PublicationStatus.ACCOUNT_DISCONNECTED.value,
            },
            {
                "$set": {
                    "publication_status": PublicationStatus.PUBLISHED.value,
                    "publication_status_reason": None,
                    "updated_at": now,
                }
            },
        )
        ver = self.settings.META_GRAPH_VERSION or "v22.0"
        return _account_doc_to_out(account_doc, api_version=ver)

    async def select_accounts(
        self,
        *,
        user_id: ObjectId,
        provider: SocialPlatform,
        selection_token: str,
        platform_account_ids: list[str],
    ) -> list[SocialAccountOut]:
        raw = await self.redis_mgr.get_async_client().get(f"oauth:select:{selection_token}")
        if not raw:
            raise UnauthorizedException(
                message="Account selection token is invalid or expired.",
                code=ErrorCode.OAUTH_STATE_INVALID,
            )
        data = json.loads(raw)
        if data.get("user_id") != str(user_id) or data.get("provider") != provider.value:
            raise UnauthorizedException(
                message="Unauthorized account selection token.",
                code=ErrorCode.FORBIDDEN,
            )

        # Consume once ownership is verified
        await self.redis_mgr.get_async_client().delete(f"oauth:select:{selection_token}")

        candidates_by_id = {c["platform_account_id"]: c for c in data.get("candidates", [])}
        selected_ids = list(dict.fromkeys(platform_account_ids))
        missing = [pid for pid in selected_ids if pid not in candidates_by_id]
        if missing:
            raise ValidationException(
                message="One or more selected account IDs were not authorized.",
                details={"invalid_account_ids": missing},
            )

        from datetime import datetime

        token_expires_at = (
            datetime.fromisoformat(data["expires_at"]) if data.get("expires_at") else None
        )
        refresh_expires_at = (
            datetime.fromisoformat(data["refresh_expires_at"])
            if data.get("refresh_expires_at")
            else None
        )

        saved_accounts: list[SocialAccountOut] = []
        for pid in selected_ids:
            cand = candidates_by_id[pid]
            has_page_token = bool(cand.get("page_access_token_encrypted"))
            access_enc = cand.get("page_access_token_encrypted") or data["access_token_encrypted"]
            # Facebook Page tokens minted from a long-lived User token do not expire in 60 days.
            effective_expires_at = (
                None
                if (provider == SocialPlatform.FACEBOOK and has_page_token)
                else token_expires_at
            )
            saved = await self._upsert_connected_candidate(
                user_id=user_id,
                provider=provider,
                platform_account_id=pid,
                account_type=cand["account_type"],
                username=cand["username"],
                display_name=cand["display_name"],
                profile_image_url=cand.get("profile_image_url"),
                metadata=cand.get("metadata", {}),
                scopes=data.get("scopes", []),
                access_token_encrypted=access_enc,
                refresh_token_encrypted=data.get("refresh_token_encrypted"),
                token_type=data.get("token_type", "Bearer"),
                token_expires_at=effective_expires_at,
                refresh_expires_at=refresh_expires_at,
            )
            saved_accounts.append(saved)

        await self.redis_mgr.invalidate_user_cache(str(user_id))
        await self.activity_logs.record(
            user_id=user_id,
            action="social_account.connected",
            resource_type="social_account",
            metadata={"provider": provider.value, "count": len(saved_accounts)},
        )
        return saved_accounts

    async def validate_connection(self, user_id: ObjectId, account_id: str) -> SocialAccountOut:
        account = await self.accounts.find_owned_by_id(account_id, user_id)
        checked = assert_resource_owner(
            account, user_id, not_found_message="Connected account not found."
        )

        access_token = await self.token_service.get_valid_access_token_async(
            self.db, user_id=user_id, account=checked
        )
        adapter = get_social_adapter(checked["platform"], settings=self.settings)
        valid, err_msg = await adapter.validate_connection(access_token, checked)
        now = utc_now()
        update_fields: dict[str, Any] = {
            "status": ConnectionStatus.CONNECTED if valid else ConnectionStatus.ERROR,
            "last_validated_at": now,
            "last_error": None if valid else err_msg,
        }
        if valid:
            if isinstance(adapter, InstagramAdapter):
                auth_method = (checked.get("metadata") or {}).get("auth_method")
                live_scopes = await adapter.fetch_granted_scopes(
                    access_token, auth_method=auth_method
                )
            else:
                live_scopes = await adapter.fetch_granted_scopes(access_token)
            if live_scopes:
                update_fields["scopes"] = live_scopes
                if checked.get("platform") == SocialPlatform.INSTAGRAM.value:
                    meta = dict(checked.get("metadata") or {})
                    meta["insights_permission_granted"] = any(
                        s in live_scopes
                        for s in (
                            "instagram_manage_insights",
                            "instagram_business_manage_insights",
                        )
                    )
                    update_fields["metadata"] = meta
                await self.oauth_conns.col.update_one(
                    {
                        "user_id": user_id,
                        "social_account_id": checked["_id"],
                        "revoked_at": None,
                    },
                    {"$set": {"scopes": live_scopes, "updated_at": now}},
                )
                if checked.get("platform") == SocialPlatform.INSTAGRAM.value:
                    await self._clear_stale_ig_permission_errors(
                        user_id=user_id,
                        social_account_id=checked["_id"],
                        scopes=live_scopes,
                    )

        updated = await self.accounts.update_owned_by_id(
            checked["_id"],
            user_id,
            update_fields,
        )
        assert updated is not None
        if valid and checked.get("platform") == SocialPlatform.LINKEDIN.value:
            live_userinfo = None
            try:
                from app.integrations.linkedin.adapter import LinkedInAdapter

                if isinstance(adapter, LinkedInAdapter):
                    live_userinfo = await adapter.fetch_userinfo(access_token)
            except Exception:
                live_userinfo = None
            updated = await self._repair_linkedin_account_if_needed(
                user_id, updated, live_userinfo=live_userinfo
            )
        await self.redis_mgr.invalidate_user_cache(str(user_id))
        ver = self.settings.META_GRAPH_VERSION or "v22.0"
        return _account_doc_to_out(updated, api_version=ver, settings=self.settings)

    async def disconnect_connection(self, user_id: ObjectId, account_id: str) -> None:
        account = await self.accounts.find_owned_by_id(account_id, user_id)
        checked = assert_resource_owner(
            account, user_id, not_found_message="Connected account not found."
        )

        try:
            oauth_doc = await self.oauth_conns.find_by_social_account(user_id, checked["_id"])
            if oauth_doc:
                token = self.token_service.decrypt_token(oauth_doc["access_token_encrypted"])
                adapter = get_social_adapter(checked["platform"], settings=self.settings)
                await adapter.revoke_connection(token)
        except Exception as exc:
            logger.warning(
                "remote_oauth_revoke_failed", account_id=str(checked["_id"]), error=str(exc)
            )

        await self.oauth_conns.mark_revoked(user_id, checked["_id"])
        await self.accounts.update_owned_by_id(
            checked["_id"],
            user_id,
            {"status": ConnectionStatus.DISCONNECTED, "last_error": None},
        )
        now = utc_now()
        # Preserve all publication records, captions, archived media, and collected analytics;
        # mark publication_status/sync_status as account_disconnected so live sync stops cleanly.
        await self.db[Collections.PUBLISH_JOBS].update_many(
            {
                "user_id": user_id,
                "social_account_id": checked["_id"],
                "status": PublishJobStatus.PUBLISHED.value,
                "publication_status": {
                    "$nin": [
                        PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value,
                        PublicationStatus.DELETED_EXTERNALLY.value,
                    ]
                },
            },
            {
                "$set": {
                    "publication_status": PublicationStatus.ACCOUNT_DISCONNECTED.value,
                    "publication_status_reason": "Account disconnected. Reconnect this account to refresh insights.",
                    "analytics_sync_status": AnalyticsSyncStatus.ACCOUNT_DISCONNECTED.value,
                    "updated_at": now,
                }
            },
        )
        await self.redis_mgr.invalidate_user_cache(str(user_id))
        await self.activity_logs.record(
            user_id=user_id,
            action="social_account.disconnected",
            resource_type="social_account",
            resource_id=str(checked["_id"]),
            metadata={"platform": checked["platform"]},
        )

    async def _ensure_no_cross_user_claim(
        self,
        *,
        user_id: ObjectId,
        platform: SocialPlatform,
        platform_account_id: str,
    ) -> None:
        existing_other = await self.accounts.col.find_one(
            {
                "platform": platform.value,
                "platform_account_id": platform_account_id,
                "user_id": {"$ne": user_id},
                "status": {"$ne": ConnectionStatus.DISCONNECTED},
            }
        )
        if existing_other is not None:
            raise ConflictException(
                message=(
                    f"This {platform.value.title()} destination is already connected "
                    "by another SocialSphere user."
                )
            )

    async def create_telegram_challenge(
        self, *, user_id: ObjectId, chat_id: str
    ) -> dict[str, Any]:
        from app.integrations.telegram.adapter import TelegramAdapter

        adapter = TelegramAdapter(self.settings)
        adapter.ensure_configured()
        normalized = adapter.normalize_chat_id(chat_id)
        if normalized.lstrip("-").isdigit():
            await self._ensure_no_cross_user_claim(
                user_id=user_id,
                platform=SocialPlatform.TELEGRAM,
                platform_account_id=normalized,
            )

        bot_info = await adapter.get_me()
        code = f"ss-tg-{generate_opaque_token(12)}"
        payload = {"user_id": str(user_id), "chat_id": normalized}
        await self.redis_mgr.get_async_client().set(
            f"tg:challenge:{user_id}:{code}",
            json.dumps(payload),
            ex=600,
        )
        bot_username = bot_info.get("username") or self.settings.TELEGRAM_BOT_USERNAME or "bot"
        return {
            "provider": SocialPlatform.TELEGRAM.value,
            "chat_id": normalized,
            "verification_code": code,
            "expires_in_seconds": 600,
            "bot_username": bot_username,
            "instructions": (
                f"1) For channels/groups, add @{bot_username} as an administrator with Post Messages rights in {normalized} "
                f"(or for private bot chats, start @{bot_username} first). "
                f"2) Post '{code}' in that chat/channel (or place it in the pinned message/description). "
                "3) Submit chat_id and verification_code to verify and connect."
            ),
        }

    async def connect_telegram_destination(
        self,
        *,
        user_id: ObjectId,
        chat_id: str,
        verification_code: str,
    ) -> SocialAccountOut:
        from app.integrations.telegram.adapter import TelegramAdapter

        adapter = TelegramAdapter(self.settings)
        adapter.ensure_configured()
        normalized = adapter.normalize_chat_id(chat_id)

        redis = self.redis_mgr.get_async_client()
        key = f"tg:challenge:{user_id}:{verification_code.strip()}"
        raw = await redis.get(key)
        if not raw:
            raise UnauthorizedException(
                message="Telegram verification challenge is invalid or expired.",
                code=ErrorCode.OAUTH_STATE_INVALID,
            )
        challenge_data = json.loads(raw)
        if challenge_data.get("user_id") != str(user_id) or challenge_data.get("chat_id") != normalized:
            raise UnauthorizedException(
                message="Verification code does not match the requested Telegram destination or user.",
                code=ErrorCode.FORBIDDEN,
            )

        cached_texts: list[str] = []
        try:
            chat_info = await adapter.get_chat(normalized)
            canonical_chat_id = str(chat_info.get("id") or normalized)
            for c_key in {f"tg:verify_msg:{normalized}", f"tg:verify_msg:{canonical_chat_id}"}:
                vals = await redis.lrange(c_key, 0, 25)
                if vals:
                    cached_texts.extend(
                        v.decode("utf-8", errors="ignore") if isinstance(v, bytes) else str(v)
                        for v in vals
                    )
        except Exception as exc:
            logger.debug("telegram_cached_verify_lookup_failed", error=str(exc))

        candidate = await adapter.verify_and_inspect_destination(
            chat_id=normalized,
            verification_code=verification_code.strip(),
            cached_texts=cached_texts or None,
        )
        await self._ensure_no_cross_user_claim(
            user_id=user_id,
            platform=SocialPlatform.TELEGRAM,
            platform_account_id=candidate.platform_account_id,
        )
        await redis.delete(key)

        saved = await self._upsert_connected_candidate(
            user_id=user_id,
            provider=SocialPlatform.TELEGRAM,
            platform_account_id=candidate.platform_account_id,
            account_type=candidate.account_type,
            username=candidate.username,
            display_name=candidate.display_name,
            profile_image_url=None,
            metadata=candidate.metadata,
            scopes=list(candidate.metadata.get("permissions") or ["can_post_messages"]),
            access_token_encrypted=self.token_service.encrypt_token("telegram_bot_managed"),
            token_type="Bot",  # noqa: S106
            token_expires_at=None,
        )
        if candidate.metadata.get("photo_file_id"):
            avatar_path = f"{self.settings.API_PREFIX}/connections/telegram/{saved.id}/avatar"
            await self.accounts.update_owned_by_id(
                to_object_id(saved.id, field_name="account_id"),
                user_id,
                {"profile_image_url": avatar_path},
            )
            saved.profile_image_url = avatar_path
        await self.redis_mgr.invalidate_user_cache(str(user_id))
        await self.activity_logs.record(
            user_id=user_id,
            action="social_account.connected",
            resource_type="social_account",
            resource_id=saved.id,
            metadata={"provider": SocialPlatform.TELEGRAM.value},
        )
        await self.audit_logs.record(
            actor_id=user_id,
            actor_role="user",
            action="telegram.destination_verified",
            target_type="social_account",
            target_id=saved.id,
            details={"chat_id": candidate.platform_account_id},
        )
        return saved

    async def connect_whatsapp_cloud_api(
        self,
        *,
        user_id: ObjectId,
        phone_number_id: str,
        waba_id: str | None,
        access_token: str,
    ) -> SocialAccountOut:
        from app.integrations.whatsapp.adapter import WhatsAppAdapter

        adapter = WhatsAppAdapter(self.settings)
        ok, details = await adapter.validate_cloud_api(
            access_token=access_token.strip(),
            phone_number_id=phone_number_id.strip(),
            waba_id=waba_id.strip() if waba_id else None,
        )
        if not ok:
            raise ExternalProviderException(
                message=str(details.get("message") or "WhatsApp Cloud API credential validation failed."),
                code=str(details.get("error_code") or ErrorCode.PROVIDER_ERROR),
                status_code=400 if int(details.get("http_status") or 400) < 500 else 502,
            )

        verified_phone_id = str(details.get("phone_number_id") or phone_number_id.strip())
        await self._ensure_no_cross_user_claim(
            user_id=user_id,
            platform=SocialPlatform.WHATSAPP,
            platform_account_id=verified_phone_id,
        )
        display_num = str(details.get("display_phone_number") or verified_phone_id)
        verified_name = str(details.get("verified_name") or display_num)
        from datetime import datetime

        token_exp: datetime | None = None
        if details.get("token_expires_at"):
            try:
                token_exp = datetime.fromisoformat(str(details["token_expires_at"]))
            except ValueError:
                token_exp = None
        granted_scopes = list(
            details.get("granted_permissions")
            or ["whatsapp_business_messaging", "whatsapp_business_management"]
        )
        saved = await self._upsert_connected_candidate(
            user_id=user_id,
            provider=SocialPlatform.WHATSAPP,
            platform_account_id=verified_phone_id,
            account_type=AccountType.WHATSAPP_BUSINESS,
            username=display_num,
            display_name=verified_name,
            profile_image_url=None,
            metadata={
                "waba_id": details.get("waba_id") or (waba_id.strip() if waba_id else None),
                "waba_name": details.get("waba_name"),
                "display_phone_number": display_num,
                "quality_rating": details.get("quality_rating"),
                "code_verification_status": details.get("code_verification_status"),
                "connection_mode": "cloud_api",
            },
            scopes=granted_scopes,
            access_token_encrypted=self.token_service.encrypt_token(access_token.strip()),
            token_type="Bearer",  # noqa: S106
            token_expires_at=token_exp,
        )
        await self.redis_mgr.invalidate_user_cache(str(user_id))
        await self.activity_logs.record(
            user_id=user_id,
            action="social_account.connected",
            resource_type="social_account",
            resource_id=saved.id,
            metadata={"provider": SocialPlatform.WHATSAPP.value, "mode": "cloud_api"},
        )
        return saved

    async def set_primary_platform_account(
        self,
        *,
        user_id: ObjectId,
        platform: SocialPlatform,
        account_id: str,
        board_id: str | None = None,
    ) -> SocialAccountOut:
        account = await self.accounts.find_owned_by_id(account_id, user_id)
        checked = assert_resource_owner(
            account, user_id, not_found_message="Connected account not found."
        )
        if checked.get("platform") != platform.value or checked.get("status") == ConnectionStatus.DISCONNECTED:
            raise NotFoundException(message=f"No active {platform.value} connection matched account_id.")

        all_for_platform = await self.accounts.list_for_user(user_id, platform=platform.value)
        for item in all_for_platform:
            meta = dict(item.get("metadata") or {})
            meta["is_primary"] = item["_id"] == checked["_id"]
            if item["_id"] == checked["_id"] and board_id:
                meta["default_board_id"] = board_id
            await self.accounts.update_owned_by_id(item["_id"], user_id, {"metadata": meta})

        refreshed = await self.accounts.find_owned_by_id(checked["_id"], user_id)
        assert refreshed is not None
        return _account_doc_to_out(refreshed)

    async def test_platform_connections(
        self, *, user_id: ObjectId, platform: SocialPlatform
    ) -> dict[str, Any]:
        adapter = get_social_adapter(platform, settings=self.settings)
        if not adapter.is_configured():
            _, reason = self.settings.validate_platform_config(platform.value)
            raise ExternalProviderException(
                message=reason or f"{platform.value.title()} is not configured.",
                code=ErrorCode.PROVIDER_UNCONFIGURED,
                status_code=503,
            )
        accounts = await self.accounts.list_for_user(user_id, platform=platform.value)
        if not accounts:
            raise NotFoundException(
                message=f"No connected {platform.value} accounts found for your user."
            )
        validated = [await self.validate_connection(user_id, str(acc["_id"])) for acc in accounts]
        all_ok = all(item.status == ConnectionStatus.CONNECTED for item in validated)
        return {
            "provider": platform.value,
            "all_valid": all_ok,
            "checked_count": len(validated),
            "accounts": [item.model_dump(mode="json") for item in validated],
        }

    async def disconnect_platform_connections(
        self, *, user_id: ObjectId, platform: SocialPlatform
    ) -> int:
        accounts = await self.accounts.list_for_user(user_id, platform=platform.value)
        if not accounts:
            raise NotFoundException(
                message=f"No connected {platform.value} accounts found for your user."
            )
        for acc in accounts:
            await self.disconnect_connection(user_id, str(acc["_id"]))
        return len(accounts)
