import asyncio
import io
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from app.core.database import Collections, get_db_manager
from app.core.redis import get_redis_manager
from app.enums.media import MediaStatus
from app.enums.post import PublishJobStatus
from app.enums.social import AccountType, ConnectionStatus, SocialPlatform
from app.integrations.base import OAuthTokenBundle, SocialProfileCandidate
from app.services.token_service import TokenService
from app.utils.time import utc_now
from bson import ObjectId
from httpx import AsyncClient
from PIL import Image


def _make_png_bytes(width: int = 32, height: int = 32) -> bytes:
    img = Image.new("RGB", (width, height), color=(20, 120, 220))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_social_connection_oauth_multi_account_selection_and_encryption(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="oauth_conn@example.com")
    headers = user["headers"]

    # Initiate connection
    auth_resp = await client.post(
        "/api/v1/connections/instagram/authorize",
        headers=headers,
        json={"redirect_path": "/connections"},
    )
    assert auth_resp.status_code == 200, auth_resp.text
    auth_url = auth_resp.json()["data"]["authorization_url"]
    state = auth_url.split("state=")[1].split("&")[0]

    candidates = [
        SocialProfileCandidate(
            platform_account_id="ig_111",
            account_type=AccountType.INSTAGRAM_BUSINESS,
            username="brand_one",
            display_name="Brand One",
            profile_image_url="https://cdn.example.com/1.jpg",
        ),
        SocialProfileCandidate(
            platform_account_id="ig_222",
            account_type=AccountType.INSTAGRAM_CREATOR,
            username="brand_two",
            display_name="Brand Two",
            profile_image_url="https://cdn.example.com/2.jpg",
        ),
    ]
    bundle = OAuthTokenBundle(
        access_token="secret_ig_access_token_value",
        refresh_token="secret_ig_refresh_token_value",
        expires_at=utc_now() + timedelta(days=30),
        scopes=["instagram_basic", "instagram_content_publish"],
    )

    with (
        patch(
            "app.integrations.instagram.adapter.InstagramAdapter.exchange_authorization_code",
            new=AsyncMock(return_value=bundle),
        ),
        patch(
            "app.integrations.instagram.adapter.InstagramAdapter.fetch_available_accounts",
            new=AsyncMock(return_value=candidates),
        ),
    ):
        cb_resp = await client.get(
            f"/api/v1/connections/instagram/callback?code=mycode&state={state}"
        )
        assert cb_resp.status_code == 200, cb_resp.text
        cb_data = cb_resp.json()["data"]
        assert cb_data["selection_required"] is True
        selection_token = cb_data["selection_token"]
        assert "secret_ig_access_token_value" not in cb_resp.text

        # Replay of consumed OAuth state fails
        replay = await client.get(
            f"/api/v1/connections/instagram/callback?code=mycode&state={state}"
        )
        assert replay.status_code == 401

    # Fetch available accounts
    avail = await client.get(
        f"/api/v1/connections/instagram/available-accounts?selection_token={selection_token}",
        headers=headers,
    )
    assert avail.status_code == 200
    assert len(avail.json()["data"]) == 2

    # Select BOTH Instagram accounts for the same user
    select_resp = await client.post(
        "/api/v1/connections/instagram/select-accounts",
        headers=headers,
        json={
            "selection_token": selection_token,
            "platform_account_ids": ["ig_111", "ig_222"],
        },
    )
    assert select_resp.status_code == 200, select_resp.text
    connected = select_resp.json()["data"]
    assert len(connected) == 2

    # Verify tokens are encrypted in MongoDB and never exposed via API
    db = get_db_manager().get_async_db()
    oauth_rows = (
        await db[Collections.OAUTH_CONNECTIONS]
        .find({"user_id": ObjectId(user["user"]["id"])})
        .to_list(length=10)
    )
    assert len(oauth_rows) == 2
    for row in oauth_rows:
        assert row["access_token_encrypted"] != "secret_ig_access_token_value"

    list_resp = await client.get("/api/v1/connections", headers=headers)
    assert list_resp.status_code == 200
    assert "secret_ig_access_token_value" not in list_resp.text
    assert len(list_resp.json()["data"]) == 2


@pytest.mark.asyncio
async def test_concurrent_token_refresh_uses_distributed_lock(
    verified_user_factory: Any,
) -> None:
    user = await verified_user_factory(email="lock_refresh@example.com")
    uid = ObjectId(user["user"]["id"])
    db = get_db_manager().get_async_db()
    redis_mgr = get_redis_manager()
    token_svc = TokenService(redis_mgr=redis_mgr)

    acct_res = await db[Collections.SOCIAL_ACCOUNTS].insert_one(
        {
            "user_id": uid,
            "platform": SocialPlatform.X.value,
            "account_type": AccountType.X_USER.value,
            "platform_account_id": "x_999",
            "username": "xtester",
            "display_name": "X Tester",
            "status": ConnectionStatus.CONNECTED.value,
            "created_at": utc_now(),
            "updated_at": utc_now(),
        }
    )
    await db[Collections.OAUTH_CONNECTIONS].insert_one(
        {
            "user_id": uid,
            "social_account_id": acct_res.inserted_id,
            "platform": SocialPlatform.X.value,
            "access_token_encrypted": token_svc.encrypt_token("old_access"),
            "refresh_token_encrypted": token_svc.encrypt_token("old_refresh"),
            "token_expires_at": utc_now() - timedelta(minutes=1),
            "revoked_at": None,
            "created_at": utc_now(),
            "updated_at": utc_now(),
        }
    )
    acct = await db[Collections.SOCIAL_ACCOUNTS].find_one({"_id": acct_res.inserted_id})
    assert acct is not None

    refresh_calls = 0

    async def _slow_refresh(self: Any, refresh_token: str) -> OAuthTokenBundle:
        nonlocal refresh_calls
        refresh_calls += 1
        await asyncio.sleep(0.1)
        return OAuthTokenBundle(
            access_token="fresh_access_token",
            refresh_token="fresh_refresh_token",
            expires_at=utc_now() + timedelta(hours=2),
        )

    with patch("app.integrations.twitter.adapter.XAdapter.refresh_access_token", new=_slow_refresh):
        t1 = asyncio.create_task(
            token_svc.get_valid_access_token_async(db, user_id=uid, account=acct)
        )
        await asyncio.sleep(0.02)
        t2 = asyncio.create_task(
            token_svc.get_valid_access_token_async(db, user_id=uid, account=acct)
        )
        results = await asyncio.gather(t1, t2, return_exceptions=True)

    # Refresh only executed ONCE across concurrent requests
    assert refresh_calls == 1
    assert "fresh_access_token" in results


@pytest.mark.asyncio
async def test_media_upload_validation_thumbnail_and_active_job_delete_block(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="media@example.com")
    headers = user["headers"]
    png_bytes = _make_png_bytes(64, 48)
    r2_store: dict[str, bytes] = {}

    async def _put_url(
        self: Any, *, object_key: str, content_type: str, expires_in: int | None = None
    ) -> str:
        return f"https://r2.test/{object_key}"

    async def _head_obj(self: Any, object_key: str) -> dict[str, Any]:
        data = r2_store[object_key]
        return {"ContentLength": len(data)}

    async def _get_bytes(self: Any, object_key: str, *, byte_range: str | None = None) -> bytes:
        data = r2_store[object_key]
        if byte_range and byte_range.startswith("bytes=0-"):
            end = int(byte_range.split("-")[1])
            return data[: end + 1]
        return data

    async def _put_bytes(self: Any, *, object_key: str, data: bytes, content_type: str) -> None:
        r2_store[object_key] = data

    async def _del_obj(self: Any, object_key: str) -> None:
        r2_store.pop(object_key, None)

    # Disallowed MIME type rejected
    bad_mime = await client.post(
        "/api/v1/media/upload-url",
        headers=headers,
        json={
            "filename": "payload.exe",
            "content_type": "application/x-msdownload",
            "file_size_bytes": 500,
            "media_type": "image",
        },
    )
    assert bad_mime.status_code == 422

    with (
        patch(
            "app.services.storage_service.R2StorageService.create_presigned_put_url", new=_put_url
        ),
        patch("app.services.storage_service.R2StorageService.head_object", new=_head_obj),
        patch("app.services.storage_service.R2StorageService.get_object_bytes", new=_get_bytes),
        patch("app.services.storage_service.R2StorageService.put_object_bytes", new=_put_bytes),
        patch("app.services.storage_service.R2StorageService.delete_object", new=_del_obj),
        patch(
            "app.services.storage_service.R2StorageService.create_presigned_get_url_sync",
            return_value="https://r2.test/thumb.jpg",
        ),
    ):
        # 1. Request upload URL with path-traversal filename (sanitized)
        init_resp = await client.post(
            "/api/v1/media/upload-url",
            headers=headers,
            json={
                "filename": "../../evil/photo.png",
                "content_type": "image/png",
                "file_size_bytes": len(png_bytes),
                "media_type": "image",
            },
        )
        assert init_resp.status_code == 200, init_resp.text
        init_data = init_resp.json()["data"]
        media_id = init_data["media_id"]
        obj_key = init_data["object_key"]
        assert ".." not in obj_key

        # Simulate malicious executable disguised as PNG -> fails magic bytes!
        r2_store[obj_key] = b"MZ\x90\x00not_actually_a_png_file"
        bad_complete = await client.post(
            "/api/v1/media/upload-complete",
            headers=headers,
            json={"media_id": media_id},
        )
        assert bad_complete.status_code == 422

        # Upload real PNG -> succeeds with dimensions & thumbnail
        init_resp2 = await client.post(
            "/api/v1/media/upload-url",
            headers=headers,
            json={
                "filename": "real_photo.png",
                "content_type": "image/png",
                "file_size_bytes": len(png_bytes),
                "media_type": "image",
            },
        )
        m2_id = init_resp2.json()["data"]["media_id"]
        obj_key2 = init_resp2.json()["data"]["object_key"]
        r2_store[obj_key2] = png_bytes

        good_complete = await client.post(
            "/api/v1/media/upload-complete",
            headers=headers,
            json={"media_id": m2_id},
        )
        assert good_complete.status_code == 200, good_complete.text
        m2_data = good_complete.json()["data"]
        assert m2_data["status"] == MediaStatus.READY.value
        assert m2_data["width"] == 64
        assert m2_data["height"] == 48

        # Prevent deleting media while active publishing job references it
        db = get_db_manager().get_async_db()
        job_res = await db[Collections.PUBLISH_JOBS].insert_one(
            {
                "user_id": ObjectId(user["user"]["id"]),
                "post_id": ObjectId(),
                "variant_id": ObjectId(),
                "social_account_id": ObjectId(),
                "platform": "instagram",
                "operation_id": "op_active_1",
                "idempotency_key": "op_active_1:acct",
                "snapshot": {"media_ids": [m2_id]},
                "status": PublishJobStatus.PUBLISHING.value,
                "created_at": utc_now(),
                "updated_at": utc_now(),
            }
        )
        blocked_del = await client.delete(f"/api/v1/media/{m2_id}", headers=headers)
        assert blocked_del.status_code == 409
        assert blocked_del.json()["error"]["code"] == "MEDIA_IN_USE"

        # Mark job completed -> deletion succeeds
        await db[Collections.PUBLISH_JOBS].update_one(
            {"_id": job_res.inserted_id},
            {"$set": {"status": PublishJobStatus.PUBLISHED.value}},
        )
        ok_del = await client.delete(f"/api/v1/media/{m2_id}", headers=headers)
        assert ok_del.status_code == 200
