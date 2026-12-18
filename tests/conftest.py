import os
from collections.abc import AsyncIterator
from typing import Any

import pytest_asyncio
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient

# Force isolated test environment BEFORE importing app modules
os.environ["APP_ENV"] = "test"
os.environ["FRONTEND_URL"] = "http://localhost:3000"
os.environ["BACKEND_URL"] = "http://localhost:8000"
os.environ["ALLOWED_ORIGINS"] = '["http://localhost:3000","http://127.0.0.1:3000","http://localhost:8000","http://127.0.0.1:8000","https://knora.in","https://www.knora.in","https://api.knora.in"]'
os.environ["ALLOWED_HOSTS"] = '["localhost","127.0.0.1","testserver","knora.in","www.knora.in","api.knora.in"]'
os.environ["MONGODB_TEST_DATABASE"] = "socialhub_test"
os.environ["REDIS_URL"] = "redis://127.0.0.1:6379/15"
os.environ["CELERY_BROKER_URL"] = "redis://127.0.0.1:6379/14"
os.environ["CELERY_RESULT_BACKEND"] = "redis://127.0.0.1:6379/13"
os.environ["CELERY_TASK_ALWAYS_EAGER"] = "true"
os.environ["JWT_SECRET"] = "test_jwt_secret_key_for_pytest_suite_32chars_min"
os.environ["TOKEN_ENCRYPTION_KEY"] = Fernet.generate_key().decode("utf-8")
os.environ["RATE_LIMIT_ENABLED"] = "true"
os.environ["RATE_LIMIT_DEFAULT_PER_MINUTE"] = "500"
os.environ["RATE_LIMIT_AUTH_PER_MINUTE"] = "200"
os.environ["R2_ACCOUNT_ID"] = "test_r2_account"
os.environ["R2_ACCESS_KEY"] = "test_r2_access"
os.environ["R2_SECRET_KEY"] = "test_r2_secret"
os.environ["R2_BUCKET"] = "socialhub-test-media"
os.environ["FACEBOOK_APP_ID"] = "fb_test_app"
os.environ["FACEBOOK_APP_SECRET"] = "fb_test_secret"
os.environ["FACEBOOK_CONFIG_ID"] = ""
os.environ["FACEBOOK_REDIRECT_URI"] = "http://localhost:8000/api/v1/connections/facebook/callback"
os.environ["INSTAGRAM_APP_ID"] = "ig_test_app"
os.environ["INSTAGRAM_APP_SECRET"] = "ig_test_secret"
os.environ["INSTAGRAM_CONFIG_ID"] = "ig_test_config_id"
os.environ["INSTAGRAM_REDIRECT_URI"] = "http://localhost:8000/api/v1/connections/instagram/callback"
os.environ["LINKEDIN_CLIENT_ID"] = "li_test_id"
os.environ["LINKEDIN_CLIENT_SECRET"] = "li_test_secret"
os.environ["X_CLIENT_ID"] = "x_test_id"
os.environ["X_CLIENT_SECRET"] = "x_test_secret"
os.environ["YOUTUBE_CLIENT_ID"] = "yt_test_id"
os.environ["YOUTUBE_CLIENT_SECRET"] = "yt_test_secret"
os.environ["YOUTUBE_REDIRECT_URI"] = "http://localhost:8000/api/v1/connections/youtube/callback"
os.environ["GOOGLE_CLIENT_ID"] = "google_test_id"
os.environ["GOOGLE_CLIENT_SECRET"] = "google_test_secret"
os.environ["GOOGLE_REDIRECT_URI"] = "http://localhost:8000/api/v1/auth/google/callback"
os.environ["PINTEREST_CLIENT_ID"] = "1653290"
os.environ["PINTEREST_CLIENT_SECRET"] = ""
os.environ["PINTEREST_ENABLED"] = "false"
os.environ["PINTEREST_REDIRECT_URI"] = "http://localhost:8000/api/v1/connections/pinterest/callback"
os.environ["X_REDIRECT_URI"] = "http://localhost:8000/api/v1/connections/x/callback"
os.environ["WHATSAPP_APP_ID"] = "wa_test_id"
os.environ["WHATSAPP_APP_SECRET"] = "wa_test_secret"
os.environ["WHATSAPP_PHONE_NUMBER_ID"] = "wa_test_phone_id"
os.environ["WHATSAPP_BUSINESS_ACCOUNT_ID"] = "wa_test_waba_id"
os.environ["WHATSAPP_ACCESS_TOKEN"] = "wa_test_access_token_value"
os.environ["WHATSAPP_REDIRECT_URI"] = "http://localhost:8000/api/v1/connections/whatsapp/callback"
os.environ["WHATSAPP_WEBHOOK_VERIFY_TOKEN"] = "wa_verify_test_token"
os.environ["TELEGRAM_BOT_TOKEN"] = "999999999:test_bot_token_value_123456"
os.environ["TELEGRAM_BOT_USERNAME"] = "SocialsphereTestBot"
os.environ["TELEGRAM_BOT_ID"] = "999999999"
os.environ["TELEGRAM_CHAT_ID"] = "-1009999999999"
os.environ["TELEGRAM_API_BASE_URL"] = "https://api.telegram.org"
os.environ["AI_PROVIDER"] = "gemini"
os.environ["GEMINI_API_KEY"] = "test_gemini_api_key_for_pytest_suite"
os.environ["GEMINI_MODEL"] = "gemini-4-hydrogen"
os.environ["GEMINI_API_BASE_URL"] = "https://generativelanguage.googleapis.com/v1beta"
os.environ["AI_GENERATION_ENABLED"] = "true"
os.environ["OPENAI_API_KEY"] = "sk-test-key"
os.environ["EMAIL_PROVIDER"] = "smtp"
os.environ["SMTP_HOST"] = "smtp.gmail.com"
os.environ["SMTP_PORT"] = "587"
os.environ["SMTP_USERNAME"] = "test_smtp@example.com"
os.environ["SMTP_PASSWORD"] = "test_app_password_value"
os.environ["SMTP_USE_TLS"] = "true"
os.environ["EMAIL_FROM"] = "test_smtp@example.com"
os.environ["EMAIL_FROM_NAME"] = "Socialsphere"

from app.core.config import get_settings
from app.core.database import (
    Collections,
    ensure_indexes,
    get_db_manager,
    reset_db_manager,
)
from app.core.redis import get_redis_manager, reset_redis_manager
from app.main import create_app
from app.workers.celery_app import celery_app

get_settings.cache_clear()
celery_app.conf.task_always_eager = True
celery_app.conf.task_eager_propagates = True


@pytest_asyncio.fixture(scope="function")
async def test_app() -> AsyncIterator[Any]:
    get_settings.cache_clear()
    reset_db_manager()
    reset_redis_manager()

    settings = get_settings()
    assert settings.active_database_name == "socialhub_test"

    db_mgr = get_db_manager()
    redis_mgr = get_redis_manager()

    db = await db_mgr.connect_async()
    # Clean test database & test Redis DB 15 before each test
    for col_name in await db.list_collection_names():
        await db[col_name].delete_many({})
    await ensure_indexes(db)
    await redis_mgr.get_async_client().flushdb()

    app = create_app(settings)
    yield app

    for col_name in await db.list_collection_names():
        await db[col_name].delete_many({})
    await redis_mgr.get_async_client().flushdb()
    await redis_mgr.close_async()
    await db_mgr.close_async()
    db_mgr.close_sync()
    redis_mgr.close_sync()


@pytest_asyncio.fixture(scope="function")
async def client(test_app: Any) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac


@pytest_asyncio.fixture(scope="function")
async def verified_user_factory(client: AsyncClient) -> Any:
    """Helper fixture creating and verifying a user in socialhub_test."""
    db = get_db_manager().get_async_db()

    async def _create(
        *,
        name: str = "Alice Tester",
        email: str = "alice@example.com",
        password: str = "StrongPass123!",
        verified: bool = True,
        role: str = "user",
    ) -> dict[str, Any]:
        resp = await client.post(
            "/api/v1/auth/register",
            json={"name": name, "email": email, "password": password},
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()["data"]
        user_id = data["user"]["id"]

        if verified or role != "user":
            from app.utils.time import utc_now
            from bson import ObjectId

            updates: dict[str, Any] = {}
            if verified:
                updates["is_verified"] = True
                updates["verified_at"] = utc_now()
            if role != "user":
                updates["role"] = role
            await db[Collections.USERS].update_one({"_id": ObjectId(user_id)}, {"$set": updates})
            # Refresh token to obtain JWT reflecting verified/role updates if needed
            refresh_resp = await client.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": data["refresh_token"]},
            )
            assert refresh_resp.status_code == 200, refresh_resp.text
            data = refresh_resp.json()["data"]

        headers = {"Authorization": f"Bearer {data['access_token']}"}
        return {
            "user": data["user"],
            "access_token": data["access_token"],
            "refresh_token": data["refresh_token"],
            "csrf_token": data["csrf_token"],
            "headers": headers,
        }

    return _create
