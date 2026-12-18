import base64
import json
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from app.core.database import Collections, get_db_manager
from app.core.redis import get_redis_manager
from app.enums.media import MediaStatus, MediaType
from app.enums.social import AccountType, ConnectionStatus, SocialPlatform
from app.integrations.base import PublishOutcome
from app.services.token_service import TokenService
from app.utils.time import utc_now
from bson import ObjectId
from httpx import AsyncClient


def _build_gemini_interactions_response(payload_obj: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "int_test_gemini_4_hydrogen",
        "object": "interaction",
        "model": "gemini-4-hydrogen",
        "status": "completed",
        "steps": [
            {"type": "thought", "signature": "sig_test"},
            {
                "type": "model_output",
                "content": [{"type": "text", "text": json.dumps(payload_obj)}],
            },
        ],
        "usage": {
            "total_input_tokens": 120,
            "total_output_tokens": 180,
            "total_tokens": 300,
        },
    }


async def _seed_media(
    *,
    user_id: str,
    media_type: MediaType = MediaType.IMAGE,
    mime_type: str = "image/jpeg",
    object_key: str = "uploads/test/sample.jpg",
) -> str:
    db = get_db_manager().get_async_db()
    now = utc_now()
    res = await db[Collections.MEDIA].insert_one(
        {
            "user_id": ObjectId(user_id),
            "filename": "sample.jpg" if media_type == MediaType.IMAGE else "clip.mp4",
            "object_key": object_key,
            "media_type": media_type.value,
            "mime_type": mime_type,
            "file_size_bytes": 1024,
            "status": MediaStatus.READY.value,
            "width": 1080,
            "height": 1080,
            "duration_seconds": 12.0 if media_type == MediaType.VIDEO else None,
            "created_at": now,
            "updated_at": now,
        }
    )
    return str(res.inserted_id)


async def _seed_account(
    *,
    user_id: str,
    platform: SocialPlatform,
    account_type: AccountType,
    username: str,
) -> str:
    db = get_db_manager().get_async_db()
    token_svc = TokenService(redis_mgr=get_redis_manager())
    uid = ObjectId(user_id)
    now = utc_now()
    acct_res = await db[Collections.SOCIAL_ACCOUNTS].insert_one(
        {
            "user_id": uid,
            "platform": platform.value,
            "account_type": account_type.value,
            "platform_account_id": f"{platform.value}_{username}_{ObjectId()}",
            "display_name": f"{platform.value.title()} {username}",
            "username": username,
            "status": ConnectionStatus.CONNECTED.value,
            "capabilities": {},
            "scopes": [],
            "token_expires_at": now + timedelta(days=30),
            "created_at": now,
            "updated_at": now,
        }
    )
    await db[Collections.OAUTH_CONNECTIONS].insert_one(
        {
            "user_id": uid,
            "social_account_id": acct_res.inserted_id,
            "platform": platform.value,
            "access_token_encrypted": token_svc.encrypt_token(f"tok_{username}"),
            "refresh_token_encrypted": None,
            "token_expires_at": now + timedelta(days=30),
            "revoked_at": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    return str(acct_res.inserted_id)


@pytest.mark.asyncio
async def test_ai_status_and_auth_guards(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    unauth = await client.get("/api/v1/ai/status")
    assert unauth.status_code == 401

    unverified = await verified_user_factory(email="ai_unver@example.com", verified=False)
    blocked = await client.post(
        "/api/v1/ai/generate-descriptions",
        headers=unverified["headers"],
        json={"platforms": ["instagram"], "description": "Hello"},
    )
    assert blocked.status_code == 403

    user = await verified_user_factory(email="ai_status@example.com")
    status_resp = await client.get("/api/v1/ai/status", headers=user["headers"])
    assert status_resp.status_code == 200
    data = status_resp.json()["data"]
    assert data["provider"] == "gemini"
    assert data["model"] == "gemini-4-hydrogen"
    assert data["configured"] is True
    assert data["enabled"] is True
    assert "image" in data["supported_modalities"]
    assert "video" in data["supported_modalities"]
    assert "test_gemini_api_key" not in status_resp.text


@pytest.mark.asyncio
async def test_gemini_single_multi_all_platforms_media_and_languages(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="ai_gemini@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]

    img_id = await _seed_media(user_id=uid, media_type=MediaType.IMAGE, mime_type="image/jpeg")
    vid_id = await _seed_media(
        user_id=uid,
        media_type=MediaType.VIDEO,
        mime_type="video/mp4",
        object_key="uploads/test/clip.mp4",
    )

    captured_requests: list[dict[str, Any]] = []

    async def _fake_post_gemini(
        self: Any, *, http_client: Any, body: dict[str, Any]
    ) -> dict[str, Any]:
        captured_requests.append(body)
        required_platforms = body["response_format"]["schema"]["required"]
        sample_payload: dict[str, Any] = {
            "instagram": {
                "caption": "Fresh morning launch! Coffee in every sunrise moment.",
                "hashtags": ["CoffeeLovers", "MorningVibes"],
                "alt_text": "Warm mug beside sunrise window",
            },
            "facebook": {
                "description": "Have you tried our morning brew ritual yet? Drop your favorite roast below!",
                "hashtags": ["CommunityBrew"],
                "call_to_action": "Share yours",
            },
            "linkedin": {
                "description": "Introducing our sustainably sourced morning roast crafted for focused teams.",
                "hashtags": ["Sustainability", "Leadership"],
            },
            "youtube": {
                "title": "A" * 130,
                "description": "Full walkthrough of our sustainable roast sourcing process.",
                "tags": ["coffee", "sustainability", "roastery"],
            },
            "x": {
                "text": "T" * 350,
            },
            "pinterest": {
                "title": "S" * 120,
                "description": "Discover minimalist morning brew aesthetics and artisan roast inspiration.",
                "keywords": ["coffee aesthetic", "morning routine", "artisan brew"],
            },
            "whatsapp": {
                "message_text": "Hello! Our fresh artisan roast is now available for order today.",
            },
            "telegram": {
                "message_text": "Announcement: Our sustainable artisan roast collection is live now!",
            },
        }
        return _build_gemini_interactions_response(
            {p: sample_payload[p] for p in required_platforms}
        )

    fake_img_bytes = b"\xff\xd8\xff\xe0TEST_JPEG_DATA"
    fake_vid_bytes = b"\x00\x00\x00\x18ftypmp42TEST_VIDEO"

    async def _fake_r2_bytes(self: Any, object_key: str, *, byte_range: str | None = None) -> bytes:
        return fake_vid_bytes if object_key.endswith(".mp4") else fake_img_bytes

    with (
        patch("app.services.ai_service.AIService._post_gemini_interaction", new=_fake_post_gemini),
        patch("app.services.storage_service.R2StorageService.get_object_bytes", new=_fake_r2_bytes),
    ):
        # 1. Single-platform + Telugu + R2 image understanding
        resp_single = await client.post(
            "/api/v1/ai/generate-descriptions",
            headers=headers,
            json={
                "platforms": ["instagram"],
                "media_ids": [img_id],
                "description": "Artisan filter coffee launch",
                "preferred_language": "te",
                "tone": "engaging",
            },
        )
        assert resp_single.status_code == 200, resp_single.text
        d_single = resp_single.json()["data"]
        assert d_single["platforms"] == ["instagram"]
        assert list(d_single["descriptions_by_platform"].keys()) == ["instagram"]
        assert d_single["model"] == "gemini-4-hydrogen"

        req0 = captured_requests[0]
        assert req0["model"] == "gemini-4-hydrogen"
        assert req0["store"] is False
        assert any(
            part.get("type") == "image"
            and part.get("data") == base64.b64encode(fake_img_bytes).decode("ascii")
            for part in req0["input"]
        )
        assert "Telugu" in req0["input"][0]["text"]

        # 2. All 8 platforms in a SINGLE Gemini request with Hindi + video input + length enforcement
        all_plats = [
            "instagram",
            "facebook",
            "linkedin",
            "youtube",
            "x",
            "pinterest",
            "whatsapp",
            "telegram",
        ]
        resp_all = await client.post(
            "/api/v1/ai/generate-descriptions",
            headers=headers,
            json={
                "platforms": all_plats,
                "media_ids": [vid_id],
                "description": "Global roast launch campaign",
                "preferred_language": "hi",
                "tone": "professional",
            },
        )
        assert resp_all.status_code == 200, resp_all.text
        d_all = resp_all.json()["data"]["descriptions_by_platform"]
        assert set(d_all.keys()) == set(all_plats)
        assert len(d_all["x"]["caption"]) <= 280
        assert len(d_all["youtube"]["title"]) <= 100
        assert len(d_all["pinterest"]["title"]) <= 100
        assert len(d_all["pinterest"]["caption"]) <= 500
        assert d_all["pinterest"]["keywords"] == [
            "coffee aesthetic",
            "morning routine",
            "artisan brew",
        ]

        req1 = captured_requests[1]
        assert any(
            part.get("type") == "video"
            and part.get("data") == base64.b64encode(fake_vid_bytes).decode("ascii")
            for part in req1["input"]
        )
        assert "Hindi" in req1["input"][0]["text"]


@pytest.mark.asyncio
async def test_gemini_error_handling_and_publish_history_flow(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="ai_err_pub@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]

    ig_id = await _seed_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="ig_ai_pub",
    )
    x_id = await _seed_account(
        user_id=uid,
        platform=SocialPlatform.X,
        account_type=AccountType.X_USER,
        username="x_ai_pub",
    )
    img_id = await _seed_media(user_id=uid)

    # Error scenarios: Timeout -> 504, 429 rate limit -> 429
    with patch(
        "app.services.ai_service.AIService._post_gemini_interaction",
        side_effect=httpx.ReadTimeout("timed out"),
    ):
        r_timeout = await client.post(
            "/api/v1/ai/generate-descriptions",
            headers=headers,
            json={"platforms": ["x"], "description": "Test timeout"},
        )
        assert r_timeout.status_code == 504

    from app.services.ai_service import _RetryableGeminiError

    with patch(
        "app.services.ai_service.AIService._post_gemini_interaction",
        side_effect=_RetryableGeminiError(429, "Quota exceeded"),
    ):
        r_quota = await client.post(
            "/api/v1/ai/generate-descriptions",
            headers=headers,
            json={"platforms": ["x"], "description": "Test rate limit"},
        )
        assert r_quota.status_code == 429

    with patch("app.core.config.Settings.ai_configured", False):
        r_disabled = await client.post(
            "/api/v1/ai/generate-descriptions",
            headers=headers,
            json={"platforms": ["x"], "description": "Test disabled"},
        )
        assert r_disabled.status_code == 503

    # End-to-end Draft -> AI Generate -> Save -> Publish -> History verification
    async def _mock_batch(
        self: Any, *, http_client: Any, body: dict[str, Any]
    ) -> dict[str, Any]:
        return _build_gemini_interactions_response(
            {
                "instagram": {
                    "caption": "Gemini crafted Instagram story",
                    "hashtags": ["SocialSphere", "AI"],
                    "alt_text": "Promo visual",
                },
                "x": {"text": "Gemini crafted crisp X update"},
            }
        )

    async def _mock_img(self: Any, object_key: str, *, byte_range: str | None = None) -> bytes:
        return b"\xff\xd8\xff\xe0MOCK"

    with (
        patch("app.services.ai_service.AIService._post_gemini_interaction", new=_mock_batch),
        patch("app.services.storage_service.R2StorageService.get_object_bytes", new=_mock_img),
    ):
        gen_resp = await client.post(
            "/api/v1/ai/generate-descriptions",
            headers=headers,
            json={
                "platforms": ["instagram", "x"],
                "target_account_ids": [ig_id, x_id],
                "media_ids": [img_id],
                "description": "Launching SocialSphere Gemini AI",
                "preferred_language": "en",
            },
        )
        assert gen_resp.status_code == 200
        descs = gen_resp.json()["data"]["descriptions_by_platform"]

    create_resp = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "description": "Launching SocialSphere Gemini AI",
            "media_ids": [img_id],
            "target_account_ids": [ig_id, x_id],
            "platform_configs": {
                "instagram": {
                    "caption": descs["instagram"]["caption"],
                    "hashtags": descs["instagram"]["hashtags"],
                    "is_ai_generated": True,
                },
                "x": {
                    "caption": descs["x"]["caption"],
                    "media_ids": [],
                    "content_type": "text",
                    "is_ai_generated": True,
                },
            },
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    post_data = create_resp.json()["data"]
    post_id = post_data["id"]

    # Draft reload preserves independent AI captions
    reloaded = await client.get(f"/api/v1/posts/{post_id}", headers=headers)
    assert reloaded.status_code == 200
    v_map = {v["platform"]: v for v in reloaded.json()["data"]["variants"]}
    assert v_map["instagram"]["caption"] == "Gemini crafted Instagram story"
    assert v_map["x"]["caption"] == "Gemini crafted crisp X update"

    # Publish with confirmed descriptions -> History reflects exact published text
    published_captions: dict[str, str] = {}

    def _fake_ig_pub(self: Any, **kwargs: Any) -> PublishOutcome:
        snap = kwargs.get("content_snapshot") or {}
        published_captions["instagram"] = str(snap.get("caption") or "")
        return PublishOutcome(
            success=True,
            external_post_id="ig_pub_1",
            external_post_url="https://instagram.com/p/1",
            http_status=200,
        )

    def _fake_x_pub(self: Any, **kwargs: Any) -> PublishOutcome:
        snap = kwargs.get("content_snapshot") or {}
        published_captions["x"] = str(snap.get("caption") or "")
        return PublishOutcome(
            success=True,
            external_post_id="x_pub_1",
            external_post_url="https://x.com/i/status/1",
            http_status=200,
        )

    with (
        patch("app.integrations.instagram.adapter.InstagramAdapter.publish_post_sync", new=_fake_ig_pub),
        patch("app.integrations.twitter.adapter.XAdapter.publish_post_sync", new=_fake_x_pub),
        patch(
            "app.services.storage_service.R2StorageService.create_presigned_get_url",
            new=AsyncMock(return_value="https://r2.test/signed.jpg"),
        ),
    ):
        pub_resp = await client.post(
            f"/api/v1/posts/{post_id}/publish",
            headers=headers,
            json={"confirm_publish": True, "expected_version": post_data["version"]},
        )
        assert pub_resp.status_code == 202, pub_resp.text

    assert published_captions["instagram"] == "Gemini crafted Instagram story"
    assert published_captions["x"] == "Gemini crafted crisp X update"

    hist_resp = await client.get("/api/v1/history/publications", headers=headers)
    assert hist_resp.status_code == 200
    items = hist_resp.json()["data"]["items"]
    hist_by_plat = {item["platform"]: item for item in items}
    assert hist_by_plat["instagram"]["caption_preview"].startswith("Gemini crafted Instagram story")
    assert hist_by_plat["x"]["caption_preview"].startswith("Gemini crafted crisp X update")
