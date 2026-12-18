from datetime import timedelta
from typing import Any

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.database import Database

from app.core.config import Settings, get_settings
from app.core.database import Collections
from app.core.encryption import TokenEncryptor
from app.core.exceptions import ExternalProviderException, UnauthorizedException
from app.core.logging import get_logger
from app.core.redis import RedisManager
from app.enums.social import ConnectionStatus
from app.integrations.registry import get_social_adapter
from app.utils.time import ensure_utc, utc_now

logger = get_logger(__name__)


class TokenService:
    """Manages encrypted social OAuth tokens with distributed-lock refresh concurrency safety."""

    def __init__(
        self,
        *,
        redis_mgr: RedisManager,
        settings: Settings | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.redis_mgr = redis_mgr
        self.encryptor = TokenEncryptor(self.settings)

    def encrypt_token(self, plaintext: str) -> str:
        return self.encryptor.encrypt(plaintext)

    def decrypt_token(self, ciphertext: str) -> str:
        return self.encryptor.decrypt(ciphertext)

    async def get_valid_access_token_async(
        self,
        db: AsyncDatabase,
        *,
        user_id: ObjectId,
        account: dict[str, Any],
    ) -> str:
        account_id = account["_id"]
        oauth_doc = await db[Collections.OAUTH_CONNECTIONS].find_one(
            {"user_id": user_id, "social_account_id": account_id, "revoked_at": None}
        )
        if oauth_doc is None:
            raise UnauthorizedException(
                message="Social account credentials are missing or revoked. Please reconnect."
            )

        expires_at = ensure_utc(oauth_doc.get("token_expires_at"))
        refresh_needed = expires_at is not None and expires_at <= (utc_now() + timedelta(minutes=5))
        if not refresh_needed:
            return self.decrypt_token(oauth_doc["access_token_encrypted"])

        lock_name = f"token_refresh:{account_id}"
        async with self.redis_mgr.distributed_lock(lock_name, ttl_seconds=30) as acquired:
            # Re-read inside lock in case another worker already refreshed!
            fresh_doc = await db[Collections.OAUTH_CONNECTIONS].find_one(
                {"user_id": user_id, "social_account_id": account_id, "revoked_at": None}
            )
            if fresh_doc is None:
                raise UnauthorizedException(message="Social account connection was revoked.")
            fresh_exp = ensure_utc(fresh_doc.get("token_expires_at"))
            if fresh_exp is None or fresh_exp > (utc_now() + timedelta(minutes=5)):
                return self.decrypt_token(fresh_doc["access_token_encrypted"])

            if not acquired:
                raise UnauthorizedException(
                    message="Social token refresh is already in progress. Please retry momentarily."
                )

            enc_refresh = fresh_doc.get("refresh_token_encrypted")
            if not enc_refresh:
                await db[Collections.SOCIAL_ACCOUNTS].update_one(
                    {"_id": account_id},
                    {
                        "$set": {
                            "status": ConnectionStatus.EXPIRED,
                            "last_error": "Access token expired and provider did not issue a refresh token.",
                            "updated_at": utc_now(),
                        }
                    },
                )
                raise UnauthorizedException(
                    message="Social token expired. Please reconnect your account."
                )

            adapter = get_social_adapter(account["platform"], settings=self.settings)
            plain_refresh = self.decrypt_token(enc_refresh)
            try:
                bundle = await adapter.refresh_access_token(plain_refresh)
            except ExternalProviderException as exc:
                if exc.status_code == 401:
                    await db[Collections.SOCIAL_ACCOUNTS].update_one(
                        {"_id": account_id},
                        {
                            "$set": {
                                "status": ConnectionStatus.EXPIRED,
                                "last_error": "Authorization expired or revoked. Please reconnect your account.",
                                "updated_at": utc_now(),
                            }
                        },
                    )
                    raise UnauthorizedException(
                        message=f"{str(account.get('platform', '')).title()} authorization expired. Please reconnect your account."
                    ) from exc
                raise

            now = utc_now()
            update_fields: dict[str, Any] = {
                "access_token_encrypted": self.encrypt_token(bundle.access_token),
                "token_expires_at": bundle.expires_at,
                "last_refreshed_at": now,
                "updated_at": now,
            }
            if bundle.refresh_token:
                update_fields["refresh_token_encrypted"] = self.encrypt_token(bundle.refresh_token)
            if bundle.scopes:
                update_fields["scopes"] = bundle.scopes

            await db[Collections.OAUTH_CONNECTIONS].find_one_and_update(
                {"_id": fresh_doc["_id"]},
                {"$set": update_fields},
                return_document=ReturnDocument.AFTER,
            )
            acct_set: dict[str, Any] = {
                "status": ConnectionStatus.CONNECTED,
                "token_expires_at": bundle.expires_at,
                "last_error": None,
                "updated_at": now,
            }
            if bundle.scopes:
                acct_set["scopes"] = bundle.scopes
            await db[Collections.SOCIAL_ACCOUNTS].update_one(
                {"_id": account_id},
                {"$set": acct_set},
            )
            return bundle.access_token

    def get_valid_access_token_sync(
        self,
        db: Database,
        *,
        user_id: ObjectId,
        account: dict[str, Any],
    ) -> str:
        """Synchronous token fetch and distributed-lock-protected refresh for Celery workers."""
        account_id = account["_id"]
        oauth_doc = db[Collections.OAUTH_CONNECTIONS].find_one(
            {"user_id": user_id, "social_account_id": account_id, "revoked_at": None}
        )
        if oauth_doc is None:
            raise UnauthorizedException(
                message="Social account credentials are missing or revoked."
            )

        expires_at = ensure_utc(oauth_doc.get("token_expires_at"))
        if expires_at is None or expires_at > (utc_now() + timedelta(minutes=5)):
            return self.decrypt_token(oauth_doc["access_token_encrypted"])

        lock_name = f"token_refresh:{account_id}"
        with self.redis_mgr.sync_distributed_lock(lock_name, ttl_seconds=30) as (acquired, _):
            fresh_doc = db[Collections.OAUTH_CONNECTIONS].find_one(
                {"user_id": user_id, "social_account_id": account_id, "revoked_at": None}
            )
            if fresh_doc is None:
                raise UnauthorizedException(message="Social account connection was revoked.")
            fresh_exp = ensure_utc(fresh_doc.get("token_expires_at"))
            if fresh_exp is None or fresh_exp > (utc_now() + timedelta(minutes=5)):
                return self.decrypt_token(fresh_doc["access_token_encrypted"])

            if not acquired:
                raise UnauthorizedException(
                    message="Concurrent token refresh in progress; worker should retry."
                )

            enc_refresh = fresh_doc.get("refresh_token_encrypted")
            if not enc_refresh:
                db[Collections.SOCIAL_ACCOUNTS].update_one(
                    {"_id": account_id},
                    {
                        "$set": {
                            "status": ConnectionStatus.EXPIRED,
                            "last_error": "Token expired; reconnect required.",
                            "updated_at": utc_now(),
                        }
                    },
                )
                raise UnauthorizedException(
                    message="Social access token expired and cannot auto-refresh."
                )

            adapter = get_social_adapter(account["platform"], settings=self.settings)
            try:
                bundle = adapter.refresh_access_token_sync(self.decrypt_token(enc_refresh))
            except ExternalProviderException as exc:
                if exc.status_code == 401:
                    db[Collections.SOCIAL_ACCOUNTS].update_one(
                        {"_id": account_id},
                        {
                            "$set": {
                                "status": ConnectionStatus.EXPIRED,
                                "last_error": "Authorization expired or revoked. Please reconnect your account.",
                                "updated_at": utc_now(),
                            }
                        },
                    )
                    raise UnauthorizedException(
                        message=f"{str(account.get('platform', '')).title()} authorization expired. Please reconnect your account."
                    ) from exc
                raise
            now = utc_now()
            update_fields: dict[str, Any] = {
                "access_token_encrypted": self.encrypt_token(bundle.access_token),
                "token_expires_at": bundle.expires_at,
                "last_refreshed_at": now,
                "updated_at": now,
            }
            if bundle.refresh_token:
                update_fields["refresh_token_encrypted"] = self.encrypt_token(bundle.refresh_token)
            if bundle.scopes:
                update_fields["scopes"] = bundle.scopes

            db[Collections.OAUTH_CONNECTIONS].update_one(
                {"_id": fresh_doc["_id"]}, {"$set": update_fields}
            )
            acct_set_sync: dict[str, Any] = {
                "status": ConnectionStatus.CONNECTED,
                "token_expires_at": bundle.expires_at,
                "last_error": None,
                "updated_at": now,
            }
            if bundle.scopes:
                acct_set_sync["scopes"] = bundle.scopes
            db[Collections.SOCIAL_ACCOUNTS].update_one(
                {"_id": account_id},
                {"$set": acct_set_sync},
            )
            return bundle.access_token
