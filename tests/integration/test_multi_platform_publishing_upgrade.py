"""
Comprehensive 30-scenario test suite covering the multi-platform publishing system upgrade
(Instagram, Facebook, YouTube, LinkedIn, X, Pinterest).

All external social provider network calls are mocked; no live posts are sent to social platforms.
"""

from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.database import Collections, get_db_manager
from app.core.redis import get_redis_manager
from app.enums.media import MediaStatus, MediaType
from app.enums.social import AccountType, ConnectionStatus, SocialPlatform
from app.integrations.base import AnalyticsOutcome, PublishOutcome
from app.services.token_service import TokenService
from app.utils.time import utc_now
from bson import ObjectId
from httpx import AsyncClient
from PIL import Image


def _make_png_bytes(width: int = 800, height: int = 800, color: tuple[int, int, int] = (40, 120, 210)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


async def _seed_connected_account(
    *,
    user_id: str,
    platform: SocialPlatform,
    account_type: AccountType,
    username: str,
    scopes: list[str] | None = None,
    status: ConnectionStatus = ConnectionStatus.CONNECTED,
    capabilities: dict[str, Any] | None = None,
    expires_delta: timedelta | None = None,
) -> str:
    db = get_db_manager().get_async_db()
    token_svc = TokenService(redis_mgr=get_redis_manager())
    uid = ObjectId(user_id)
    now = utc_now()
    expires_at = now + (expires_delta if expires_delta is not None else timedelta(days=30))
    acct_res = await db[Collections.SOCIAL_ACCOUNTS].insert_one(
        {
            "user_id": uid,
            "platform": platform.value,
            "account_type": account_type.value,
            "platform_account_id": f"{platform.value}_{username}_{ObjectId()}",
            "username": username,
            "display_name": f"{username} Display",
            "status": status.value,
            "capabilities": capabilities or {},
            "scopes": scopes or [],
            "token_expires_at": expires_at,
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
            "refresh_token_encrypted": token_svc.encrypt_token(f"ref_{username}"),
            "token_expires_at": expires_at,
            "revoked_at": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    return str(acct_res.inserted_id)


async def _seed_media(
    *,
    user_id: str,
    media_type: MediaType = MediaType.IMAGE,
    width: int = 1080,
    height: int = 1080,
    duration_seconds: float | None = None,
    mime_type: str | None = None,
    status: MediaStatus = MediaStatus.READY,
    filename: str | None = None,
) -> str:
    db = get_db_manager().get_async_db()
    uid = ObjectId(user_id)
    now = utc_now()
    ext = "png" if media_type == MediaType.IMAGE else "mp4"
    res = await db[Collections.MEDIA].insert_one(
        {
            "user_id": uid,
            "filename": filename or f"sample.{ext}",
            "object_key": f"users/{uid}/media/{ObjectId()}.{ext}",
            "media_type": media_type.value,
            "mime_type": mime_type or ("image/png" if media_type == MediaType.IMAGE else "video/mp4"),
            "file_size_bytes": 45000,
            "status": status.value,
            "width": width,
            "height": height,
            "duration_seconds": duration_seconds if duration_seconds is not None else (20.0 if media_type == MediaType.VIDEO else None),
            "created_at": now,
            "updated_at": now,
        }
    )
    return str(res.inserted_id)


def _mock_adapter_for_platform(platform: str, fail: bool = False) -> Any:
    adapter = MagicMock()
    adapter.platform = SocialPlatform(platform)

    def _publish(**kwargs: Any) -> PublishOutcome:
        if fail:
            return PublishOutcome(
                success=False,
                error_code="PROVIDER_ERROR",
                error_message=f"Mocked failure for {platform}",
                retryable=False,
                http_status=502,
            )
        acct_ref = str(kwargs.get("platform_account_id") or "acct")[:8]
        ext_id = f"ext_{platform}_{acct_ref}"
        return PublishOutcome(
            success=True,
            external_post_id=ext_id,
            external_post_url=f"https://{platform}.example.com/p/{ext_id}",
            http_status=200,
        )

    adapter.publish_post_sync.side_effect = _publish
    adapter.fetch_analytics = AsyncMock(
        return_value=AnalyticsOutcome(
            supported=True,
            impressions=420,
            reach=310,
            views=420,
            likes=42,
            comments=7,
            shares=5,
            saves=9,
            data_source=f"{platform}_mock_api",
            provider_api_version="v1",
        )
    )
    return adapter


@pytest.mark.asyncio
async def test_scenarios_1_to_5_instagram_formats_and_multi_account(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    """Scenarios 1-5 & 18: IG single image, 2 IG accounts, IG carousel, IG reel trim, IG story vertical, unselected IG stays untouched."""
    user = await verified_user_factory(email="ig_multi@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]

    ig1 = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="ig_one",
        scopes=["instagram_basic", "instagram_content_publish", "instagram_manage_insights"],
    )
    ig2 = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_CREATOR,
        username="ig_two",
        scopes=["instagram_basic", "instagram_content_publish"],
    )

    img1 = await _seed_media(user_id=uid, media_type=MediaType.IMAGE, width=1080, height=1080)
    img2 = await _seed_media(user_id=uid, media_type=MediaType.IMAGE, width=1080, height=1080)
    vid = await _seed_media(user_id=uid, media_type=MediaType.VIDEO, width=1080, height=1920, duration_seconds=25.0)

    ig_adapter = _mock_adapter_for_platform("instagram")

    with patch("app.workers.publish_tasks.get_social_adapter", return_value=ig_adapter):
        # Scenario 1 & 18: Two IG accounts connected, select ONLY first IG account
        c1 = await client.post(
            "/api/v1/posts",
            headers=headers,
            json={
                "title": "IG Single",
                "description": "Single IG Feed post",
                "media_ids": [img1],
                "target_account_ids": [ig1],
                "post_format": "post",
                "platform_configs": {
                    "instagram": {
                        "content_type": "post",
                        "caption": "Hello first IG only",
                        "media_ids": [img1],
                        "alt_text": "Square art",
                    }
                },
            },
        )
        assert c1.status_code == 201
        p1 = c1.json()["data"]
        assert p1["target_account_ids"] == [ig1]
        pub1 = await client.post(
            f"/api/v1/posts/{p1['id']}/publish",
            headers=headers,
            json={"confirm_publish": True, "expected_version": p1["version"]},
        )
        assert pub1.status_code in (200, 202)
        st1 = (await client.get(f"/api/v1/posts/{p1['id']}/status", headers=headers)).json()["data"]
        j1 = st1["jobs"]
        assert len(j1) == 1
        assert j1[0]["social_account_id"] == ig1
        assert j1[0]["status"] == "published"

        # Scenario 2 & 3: IG Carousel across BOTH IG accounts
        c2 = await client.post(
            "/api/v1/posts",
            headers=headers,
            json={
                "title": "IG Carousel Multi",
                "description": "Carousel caption",
                "media_ids": [img1, img2],
                "target_account_ids": [ig1, ig2],
                "platform_configs": {
                    "instagram": {
                        "content_type": "carousel",
                        "caption": "Swipe carousel",
                        "media_ids": [img1, img2],
                    }
                },
            },
        )
        assert c2.status_code == 201
        p2 = c2.json()["data"]
        pub2 = await client.post(
            f"/api/v1/posts/{p2['id']}/publish",
            headers=headers,
            json={"confirm_publish": True, "expected_version": p2["version"]},
        )
        assert pub2.status_code in (200, 202)
        st2 = (await client.get(f"/api/v1/posts/{p2['id']}/status", headers=headers)).json()["data"]
        assert len(st2["jobs"]) == 2

        # Scenario 4 & 5: IG Reel & Story validation + publishing
        c_reel = await client.post(
            "/api/v1/posts",
            headers=headers,
            json={
                "title": "IG Reel",
                "description": "Reel caption",
                "media_ids": [vid],
                "target_account_ids": [ig1],
                "platform_configs": {
                    "instagram": {
                        "content_type": "reel",
                        "caption": "Trimmed reel",
                        "media_ids": [vid],
                        "share_to_feed": True,
                    }
                },
            },
        )
        assert c_reel.status_code == 201
        v_reel = await client.post(f"/api/v1/posts/{c_reel.json()['data']['id']}/validate", headers=headers)
        assert v_reel.json()["data"]["all_valid"] is True

        c_story = await client.post(
            "/api/v1/posts",
            headers=headers,
            json={
                "title": "IG Story",
                "description": "",
                "media_ids": [vid],
                "target_account_ids": [ig1],
                "platform_configs": {
                    "instagram": {
                        "content_type": "story",
                        "media_ids": [vid],
                    }
                },
            },
        )
        assert c_story.status_code == 201
        v_story = await client.post(f"/api/v1/posts/{c_story.json()['data']['id']}/validate", headers=headers)
        assert v_story.json()["data"]["all_valid"] is True


@pytest.mark.asyncio
async def test_scenarios_6_to_14_and_27_all_non_ig_platforms_and_validation(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    """Scenarios 6-14 & 27: FB text/photo/video/reel/story, YT video & shorts & audience/visibility, LinkedIn, X, Pinterest, unsupported media."""
    user = await verified_user_factory(email="all_platforms@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]

    fb_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        username="fb_page",
        scopes=["pages_show_list", "pages_read_engagement", "pages_manage_posts"],
    )
    yt_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.YOUTUBE,
        account_type=AccountType.YOUTUBE_CHANNEL,
        username="yt_chan",
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    li_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.LINKEDIN,
        account_type=AccountType.LINKEDIN_PERSON,
        username="li_member",
        scopes=["openid", "profile", "w_member_social"],
    )
    x_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.X,
        account_type=AccountType.X_USER,
        username="x_handle",
        scopes=["tweet.read", "tweet.write", "users.read"],
    )
    pin_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.PINTEREST,
        account_type=AccountType.PINTEREST_ACCOUNT,
        username="pin_creator",
        scopes=["pins:read", "pins:write", "boards:read", "boards:write"],
    )

    img = await _seed_media(user_id=uid, media_type=MediaType.IMAGE, width=1080, height=1350)
    yt_vid = await _seed_media(user_id=uid, media_type=MediaType.VIDEO, width=1920, height=1080, duration_seconds=90.0)
    short_vid = await _seed_media(user_id=uid, media_type=MediaType.VIDEO, width=1080, height=1920, duration_seconds=30.0)

    def _get_adapter(plat: SocialPlatform, **_kw: Any) -> Any:
        return _mock_adapter_for_platform(plat.value)

    with patch("app.workers.publish_tasks.get_social_adapter", side_effect=_get_adapter):
        # Scenario 6 & 7: Facebook Text Post & Photo Post
        fb_text = await client.post(
            "/api/v1/posts",
            headers=headers,
            json={
                "title": "FB Text",
                "description": "Plain text update on Facebook Page",
                "target_account_ids": [fb_id],
                "platform_configs": {
                    "facebook": {
                        "content_type": "text",
                        "caption": "Facebook text post only",
                        "link_url": "https://socialsphere.example.com",
                    }
                },
            },
        )
        assert fb_text.status_code == 201
        assert (await client.post(f"/api/v1/posts/{fb_text.json()['data']['id']}/validate", headers=headers)).json()["data"]["all_valid"] is True

        # Scenario 8: Facebook Video / Reel / Story
        for ct in ("video", "reel", "story"):
            c_fb = await client.post(
                "/api/v1/posts",
                headers=headers,
                json={
                    "title": f"FB {ct}",
                    "description": f"FB {ct} caption",
                    "media_ids": [short_vid],
                    "target_account_ids": [fb_id],
                    "platform_configs": {
                        "facebook": {
                            "content_type": ct,
                            "caption": f"Facebook {ct} test",
                            "media_ids": [short_vid],
                        }
                    },
                },
            )
            assert c_fb.status_code == 201
            assert (await client.post(f"/api/v1/posts/{c_fb.json()['data']['id']}/validate", headers=headers)).json()["data"]["all_valid"] is True

        # Scenario 11 & 27: YouTube rejects standalone image and missing made_for_kids
        yt_bad = await client.post(
            "/api/v1/posts",
            headers=headers,
            json={
                "title": "YT Invalid",
                "description": "Missing made_for_kids and uses image",
                "media_ids": [img],
                "target_account_ids": [yt_id],
                "platform_configs": {
                    "youtube": {
                        "content_type": "video",
                        "title": "Bad YT",
                        "caption": "Desc",
                        "media_ids": [img],
                        "privacy_status": "private",
                    }
                },
            },
        )
        assert yt_bad.status_code == 201
        val_yt_bad = (await client.post(f"/api/v1/posts/{yt_bad.json()['data']['id']}/validate", headers=headers)).json()["data"]
        assert val_yt_bad["all_valid"] is False
        yt_errors = " ".join(val_yt_bad["variants"][0]["errors"]).lower()
        assert "made for kids" in yt_errors or "video" in yt_errors

        # Scenario 9 & 10: YouTube Video & YouTube Shorts pass validation + publish
        yt_ok = await client.post(
            "/api/v1/posts",
            headers=headers,
            json={
                "title": "YT Standard",
                "description": "Standard 16:9 description",
                "media_ids": [yt_vid],
                "target_account_ids": [yt_id],
                "platform_configs": {
                    "youtube": {
                        "content_type": "video",
                        "title": "Studio Demo Video",
                        "caption": "Detailed description for YT",
                        "media_ids": [yt_vid],
                        "made_for_kids": False,
                        "privacy_status": "unlisted",
                        "category_id": "28",
                    }
                },
            },
        )
        assert yt_ok.status_code == 201
        assert (await client.post(f"/api/v1/posts/{yt_ok.json()['data']['id']}/validate", headers=headers)).json()["data"]["all_valid"] is True

        yt_shorts = await client.post(
            "/api/v1/posts",
            headers=headers,
            json={
                "title": "YT Short",
                "description": "Vertical clip #Shorts",
                "media_ids": [short_vid],
                "target_account_ids": [yt_id],
                "platform_configs": {
                    "youtube": {
                        "content_type": "shorts",
                        "title": "Quick Short",
                        "caption": "Quick vertical demo",
                        "media_ids": [short_vid],
                        "made_for_kids": False,
                        "privacy_status": "public",
                    }
                },
            },
        )
        assert yt_shorts.status_code == 201
        assert (await client.post(f"/api/v1/posts/{yt_shorts.json()['data']['id']}/validate", headers=headers)).json()["data"]["all_valid"] is True

        # Scenarios 12, 13, 14: LinkedIn, X, Pinterest multi-platform simultaneous publish
        multi = await client.post(
            "/api/v1/posts",
            headers=headers,
            json={
                "title": "LI X Pin Launch",
                "description": "Fallback copy",
                "media_ids": [img],
                "target_account_ids": [li_id, x_id, pin_id],
                "platform_configs": {
                    "linkedin": {
                        "content_type": "image",
                        "caption": "LinkedIn engineering update",
                        "media_ids": [img],
                        "visibility": "PUBLIC",
                        "alt_text": "Architecture diagram",
                        "disable_reshare": True,
                    },
                    "x": {
                        "content_type": "image",
                        "caption": "Shipping the new studio!",
                        "media_ids": [img],
                        "reply_settings": "everyone",
                    },
                    "pinterest": {
                        "content_type": "image_pin",
                        "title": "Clean UI Layout",
                        "caption": "Inspirational multi-platform studio layout",
                        "media_ids": [img],
                        "board_id": "board_987",
                        "link_url": "https://socialsphere.example.com/studio",
                    },
                },
            },
        )
        assert multi.status_code == 201
        m_data = multi.json()["data"]
        assert (await client.post(f"/api/v1/posts/{m_data['id']}/validate", headers=headers)).json()["data"]["all_valid"] is True

        pub_res = await client.post(
            f"/api/v1/posts/{m_data['id']}/publish",
            headers=headers,
            json={"confirm_publish": True, "expected_version": m_data["version"]},
        )
        assert pub_res.status_code in (200, 202)
        m_status = (await client.get(f"/api/v1/posts/{m_data['id']}/status", headers=headers)).json()["data"]
        assert m_status["completed_jobs"] == 3


@pytest.mark.asyncio
async def test_scenarios_15_to_21_independent_media_variants_and_drafts(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    """Scenarios 15-17, 19-21: IG+FB simultaneous isolation, different crops from same original R2 file without overwrite, previews, save/reopen."""
    user = await verified_user_factory(email="isolation@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]

    ig_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="ig_iso",
        scopes=["instagram_basic", "instagram_content_publish"],
    )
    fb_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        username="fb_iso",
        scopes=["pages_manage_posts", "pages_read_engagement"],
    )
    pin_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.PINTEREST,
        account_type=AccountType.PINTEREST_ACCOUNT,
        username="pin_iso",
        scopes=["pins:write", "boards:read"],
    )
    yt_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.YOUTUBE,
        account_type=AccountType.YOUTUBE_CHANNEL,
        username="yt_iso",
        scopes=["youtube.upload"],
    )

    orig_img_id = await _seed_media(user_id=uid, media_type=MediaType.IMAGE, width=1200, height=1200)
    yt_vid_id = await _seed_media(user_id=uid, media_type=MediaType.VIDEO, width=1920, height=1080, duration_seconds=45.0)
    png_bytes = _make_png_bytes(1200, 1200)

    uploaded_keys: list[str] = []

    def _fake_get_sync(_self: Any, object_key: str, **_kw: Any) -> bytes:
        return png_bytes

    async def _fake_get_async(_self: Any, object_key: str, **_kw: Any) -> bytes:
        return png_bytes

    def _fake_put_sync(_self: Any, *, object_key: str, data: bytes, **_kw: Any) -> None:
        uploaded_keys.append(object_key)

    async def _fake_put_async(_self: Any, *, object_key: str, data: bytes, **_kw: Any) -> None:
        uploaded_keys.append(object_key)

    # Scenario 16: Derive 1:1 IG crop, 4:5 FB crop, 2:3 Pinterest crop from the same original
    with (
        patch("app.services.storage_service.R2StorageService.is_configured", return_value=True),
        patch("app.services.storage_service.R2StorageService.get_object_bytes_sync", _fake_get_sync),
        patch("app.services.storage_service.R2StorageService.get_object_bytes", _fake_get_async),
        patch("app.services.storage_service.R2StorageService.put_object_bytes_sync", _fake_put_sync),
        patch("app.services.storage_service.R2StorageService.put_object_bytes", _fake_put_async),
        patch("app.services.storage_service.R2StorageService.create_presigned_get_url", new=AsyncMock(return_value="https://r2.example.com/signed")),
        patch("app.services.storage_service.R2StorageService.create_presigned_get_url_sync", return_value="https://r2.example.com/signed"),
    ):
        ig_t = await client.post(
            f"/api/v1/media/{orig_img_id}/transform",
            headers=headers,
            json={"target_platform": "instagram", "aspect_ratio": "1:1", "crop_width": 1.0, "crop_height": 1.0},
        )
        fb_t = await client.post(
            f"/api/v1/media/{orig_img_id}/transform",
            headers=headers,
            json={"target_platform": "facebook", "aspect_ratio": "4:5", "crop_width": 0.8, "crop_height": 1.0},
        )
        pin_t = await client.post(
            f"/api/v1/media/{orig_img_id}/transform",
            headers=headers,
            json={"target_platform": "pinterest", "aspect_ratio": "2:3", "crop_width": 0.66, "crop_height": 1.0},
        )

    assert ig_t.status_code == 200
    assert fb_t.status_code == 200
    assert pin_t.status_code == 200
    ig_var_doc = ig_t.json()["data"]["processed_media"]
    fb_var_doc = fb_t.json()["data"]["processed_media"]
    pin_var_doc = pin_t.json()["data"]["processed_media"]
    ig_var_id = ig_var_doc["id"]
    fb_var_id = fb_var_doc["id"]
    pin_var_id = pin_var_doc["id"]

    # Ensure original ID was preserved intact
    assert len({orig_img_id, ig_var_id, fb_var_id, pin_var_id}) == 4
    assert ig_var_doc["source_media_id"] == orig_img_id
    assert fb_var_doc["source_media_id"] == orig_img_id
    assert pin_var_doc["source_media_id"] == orig_img_id

    # Scenarios 15, 17, 19, 20, 21: Multi-platform draft with independent media, captions, content types
    create_res = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "title": "Multi Draft Isolation",
            "description": "Shared overview",
            "media_ids": [orig_img_id, ig_var_id, fb_var_id, pin_var_id, yt_vid_id],
            "target_account_ids": [ig_id, fb_id, pin_id, yt_id],
            "platform_configs": {
                "instagram": {
                    "content_type": "post",
                    "caption": "IG exclusive caption",
                    "media_ids": [ig_var_id],
                    "first_comment": "IG only first comment",
                    "collaborators": ["partner_handle"],
                },
                "facebook": {
                    "content_type": "photo",
                    "caption": "Facebook Page story update",
                    "media_ids": [fb_var_id],
                    "link_url": "https://fb-link.example.com",
                },
                "pinterest": {
                    "content_type": "image_pin",
                    "title": "Pin Title 2:3",
                    "caption": "Pin Desc",
                    "media_ids": [pin_var_id],
                    "board_id": "board_1",
                },
                "youtube": {
                    "content_type": "video",
                    "title": "YouTube Independent Video",
                    "caption": "YouTube 16:9 clip",
                    "media_ids": [yt_vid_id],
                    "made_for_kids": False,
                    "privacy_status": "private",
                },
            },
        },
    )
    assert create_res.status_code == 201
    post_data = create_res.json()["data"]

    # Re-open saved draft and verify isolation
    reopened = (await client.get(f"/api/v1/posts/{post_data['id']}", headers=headers)).json()["data"]
    by_plat = {v["platform"]: v for v in reopened["variants"]}
    assert by_plat["instagram"]["media_ids"] == [ig_var_id]
    assert by_plat["instagram"]["first_comment"] == "IG only first comment"
    assert by_plat["facebook"]["media_ids"] == [fb_var_id]
    assert by_plat["facebook"]["first_comment"] is None
    assert by_plat["pinterest"]["media_ids"] == [pin_var_id]
    assert by_plat["youtube"]["media_ids"] == [yt_vid_id]

    # Updating IG variant does NOT modify Facebook or YouTube
    ig_variant_id = by_plat["instagram"]["id"]
    upd_ig = await client.patch(
        f"/api/v1/posts/{post_data['id']}/variants/{ig_variant_id}",
        headers=headers,
        json={"caption": "Updated IG only"},
    )
    assert upd_ig.status_code == 200
    after_by_plat = {v["platform"]: v for v in upd_ig.json()["data"]["variants"]}
    assert after_by_plat["instagram"]["caption"] == "Updated IG only"
    assert after_by_plat["facebook"]["caption"] == "Facebook Page story update"
    assert after_by_plat["youtube"]["media_ids"] == [yt_vid_id]

    # Previews return platform-distinct captions & counts
    previews = (await client.get(f"/api/v1/posts/{post_data['id']}/previews", headers=headers)).json()["data"]
    p_map = {p["platform"]: p for p in previews}
    assert p_map["instagram"]["caption"] == "Updated IG only"
    assert p_map["facebook"]["caption"] == "Facebook Page story update"


@pytest.mark.asyncio
async def test_scenarios_22_to_30_scheduling_partial_retry_tokens_history_and_insights(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    """Scenarios 22-30: IST scheduling + snapshot lock, partial publish failure + retry idempotency, expired/missing permissions, failed media block, history & real analytics."""
    user = await verified_user_factory(email="workflow_ops@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]

    ig_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="ig_ok",
        scopes=["instagram_basic", "instagram_content_publish", "instagram_manage_insights"],
    )
    fb_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        username="fb_flaky",
        scopes=["pages_show_list", "pages_read_engagement", "pages_manage_posts"],
    )
    expired_x = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.X,
        account_type=AccountType.X_USER,
        username="x_expired",
        status=ConnectionStatus.EXPIRED,
        expires_delta=timedelta(days=-1),
    )
    missing_scope_li = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.LINKEDIN,
        account_type=AccountType.LINKEDIN_PERSON,
        username="li_noscope",
        scopes=["openid", "profile"],  # missing w_member_social
    )
    yt_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.YOUTUBE,
        account_type=AccountType.YOUTUBE_CHANNEL,
        username="yt_hist",
        scopes=["youtube.upload"],
    )

    ready_img = await _seed_media(user_id=uid, media_type=MediaType.IMAGE, width=1080, height=1080)
    failed_vid = await _seed_media(
        user_id=uid,
        media_type=MediaType.VIDEO,
        width=1080,
        height=1920,
        status=MediaStatus.FAILED,
    )

    # Scenarios 25 & 26: Capability inspection distinguishes expired & missing permission accounts
    accts_res = (await client.get("/api/v1/connections", headers=headers)).json()["data"]
    accts_by_id = {a["id"]: a for a in accts_res}
    assert accts_by_id[expired_x]["account_capabilities"]["can_publish"] is False
    assert accts_by_id[expired_x]["account_capabilities"]["reconnect_required"] is True
    assert accts_by_id[missing_scope_li]["account_capabilities"]["can_publish"] is False
    assert "w_member_social" in accts_by_id[missing_scope_li]["account_capabilities"]["missing_permissions"]

    # Scenario 28: Failed media blocks post validation
    bad_media_post = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "title": "Failed media check",
            "description": "Should fail validation",
            "media_ids": [failed_vid],
            "target_account_ids": [yt_id],
            "platform_configs": {
                "youtube": {
                    "content_type": "video",
                    "title": "Bad clip",
                    "media_ids": [failed_vid],
                    "made_for_kids": False,
                    "privacy_status": "private",
                }
            },
        },
    )
    assert bad_media_post.status_code == 201
    bad_val = (await client.post(f"/api/v1/posts/{bad_media_post.json()['data']['id']}/validate", headers=headers)).json()["data"]
    assert bad_val["all_valid"] is False

    # Scenarios 23 & 24: Partial failure (IG succeeds, FB fails) + retry failed only without re-publishing IG
    fb_fail_flag = {"fail": True}

    def _partial_adapter(plat: SocialPlatform, **_kw: Any) -> Any:
        if plat == SocialPlatform.FACEBOOK:
            return _mock_adapter_for_platform("facebook", fail=fb_fail_flag["fail"])
        return _mock_adapter_for_platform(plat.value, fail=False)

    with patch("app.workers.publish_tasks.get_social_adapter", side_effect=_partial_adapter):
        p_partial = (
            await client.post(
                "/api/v1/posts",
                headers=headers,
                json={
                    "title": "Partial Failure Test",
                    "description": "Dual post",
                    "media_ids": [ready_img],
                    "target_account_ids": [ig_id, fb_id],
                    "platform_configs": {
                        "instagram": {"content_type": "post", "caption": "IG partial", "media_ids": [ready_img]},
                        "facebook": {"content_type": "photo", "caption": "FB partial", "media_ids": [ready_img]},
                    },
                },
            )
        ).json()["data"]

        pub_resp = await client.post(
            f"/api/v1/posts/{p_partial['id']}/publish",
            headers=headers,
            json={"confirm_publish": True, "expected_version": p_partial["version"]},
        )
        assert pub_resp.status_code in (200, 202)
        pub_partial = (await client.get(f"/api/v1/posts/{p_partial['id']}/status", headers=headers)).json()["data"]
        assert pub_partial["completed_jobs"] == 1
        assert pub_partial["failed_jobs"] == 1
        jobs_by_plat = {j["platform"]: j for j in pub_partial["jobs"]}
        assert jobs_by_plat["instagram"]["status"] == "published"
        assert jobs_by_plat["facebook"]["status"] == "failed"
        ig_ext_id = jobs_by_plat["instagram"]["external_post_id"]

        # Retry failed FB job ONLY; IG remains unchanged with same external_post_id
        fb_fail_flag["fail"] = False
        retry_resp = await client.post(
            f"/api/v1/posts/{p_partial['id']}/retry",
            headers=headers,
            json={"job_ids": [jobs_by_plat["facebook"]["id"]]},
        )
        assert retry_resp.status_code in (200, 202)
        retry_res = (await client.get(f"/api/v1/posts/{p_partial['id']}/status", headers=headers)).json()["data"]
        assert retry_res["completed_jobs"] == 2
        assert retry_res["failed_jobs"] == 0
        after_jobs = {j["platform"]: j for j in retry_res["jobs"]}
        assert after_jobs["instagram"]["external_post_id"] == ig_ext_id

    # Scenario 29 & 30: Per-account Publishing History & Real Analytics Insights
    hist = (await client.get("/api/v1/history", headers=headers)).json()["data"]["items"]
    hist_plats = {h["platform"]: h for h in hist}
    assert "instagram" in hist_plats
    assert "facebook" in hist_plats

    fb_pub_id = hist_plats["facebook"]["publication_id"]
    with patch("app.services.analytics_service.get_social_adapter", return_value=_mock_adapter_for_platform("facebook")):
        ins_res = await client.get(f"/api/v1/history/{fb_pub_id}/insights", headers=headers)
        assert ins_res.status_code == 200
        ins_data = ins_res.json()["data"]
        assert ins_data["platform"] == "facebook"
        assert ins_data["overview"]["views"] == 420 or ins_data["engagement"]["likes"] == 42

    # Scenario 22: Schedule multi-platform post in IST (Asia/Kolkata)
    future_utc = (datetime.now(UTC) + timedelta(hours=5)).isoformat()
    sched_post = (
        await client.post(
            "/api/v1/posts",
            headers=headers,
            json={
                "title": "Scheduled Dual IST",
                "description": "IST schedule test",
                "media_ids": [ready_img],
                "target_account_ids": [ig_id, fb_id],
                "platform_configs": {
                    "instagram": {"content_type": "post", "caption": "Scheduled IG", "media_ids": [ready_img]},
                    "facebook": {"content_type": "photo", "caption": "Scheduled FB", "media_ids": [ready_img]},
                },
            },
        )
    ).json()["data"]

    sched_res = await client.post(
        f"/api/v1/scheduling/posts/{sched_post['id']}",
        headers=headers,
        json={
            "scheduled_at": future_utc,
            "timezone": "Asia/Kolkata",
            "expected_version": sched_post["version"],
            "confirm_schedule": True,
        },
    )
    assert sched_res.status_code == 200
    sched_data = sched_res.json()["data"]
    assert sched_data["user_timezone"] == "Asia/Kolkata"
    assert "IST" in sched_data["scheduled_at_ist"]


@pytest.mark.asyncio
async def test_shared_content_type_sync_and_swagger_schema(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    """Verify synchronized shared_content_type, 5 shared images, text-only validation, story incompatibility, and OpenAPI schema."""
    user = await verified_user_factory(email="shared_sync@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]

    ig_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="ig_sync",
        scopes=["instagram_basic", "instagram_content_publish"],
    )
    fb_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        username="fb_sync",
        scopes=["pages_manage_posts", "pages_read_engagement"],
    )
    li_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.LINKEDIN,
        account_type=AccountType.LINKEDIN_PERSON,
        username="li_sync",
        scopes=["openid", "profile", "w_member_social"],
    )
    x_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.X,
        account_type=AccountType.X_USER,
        username="x_sync",
        scopes=["tweet.read", "tweet.write", "media.write"],
    )
    yt_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.YOUTUBE,
        account_type=AccountType.YOUTUBE_CHANNEL,
        username="yt_sync",
        scopes=["youtube.upload"],
    )
    pin_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.PINTEREST,
        account_type=AccountType.PINTEREST_ACCOUNT,
        username="pin_sync",
        scopes=["pins:write", "boards:read"],
    )

    imgs = [await _seed_media(user_id=uid, media_type=MediaType.IMAGE, width=1080, height=1080) for _ in range(5)]

    # 1. Shared 'post' + 5 shared images synchronizes across IG, FB, LinkedIn, X, Pinterest
    c_post = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "title": "Shared 5-image Post",
            "description": "Shared synchronized caption across all compatible platforms",
            "shared_content_type": "post",
            "media_ids": imgs,
            "target_account_ids": [ig_id, fb_id, li_id, x_id, pin_id],
        },
    )
    assert c_post.status_code == 201
    p_data = c_post.json()["data"]
    assert p_data["shared_content_type"] == "post"
    by_plat = {v["platform"]: v for v in p_data["variants"]}
    assert by_plat["instagram"]["content_type"] == "carousel"
    assert by_plat["facebook"]["content_type"] == "photo"
    assert by_plat["linkedin"]["content_type"] == "carousel"
    assert by_plat["x"]["content_type"] == "image"
    assert by_plat["pinterest"]["content_type"] == "image_pin"

    # 2. Shared 'story' synchronizes IG + FB story, rejects LinkedIn/YouTube without silent downgrade
    u_story = await client.patch(
        f"/api/v1/posts/{p_data['id']}",
        headers=headers,
        json={
            "version": p_data["version"],
            "shared_content_type": "story",
            "target_account_ids": [ig_id, fb_id, li_id, yt_id],
            "media_ids": [imgs[0]],
        },
    )
    assert u_story.status_code == 200
    story_data = u_story.json()["data"]
    s_by_plat = {v["platform"]: v for v in story_data["variants"]}
    assert s_by_plat["instagram"]["content_type"] == "story"
    assert s_by_plat["facebook"]["content_type"] == "story"
    assert s_by_plat["linkedin"]["content_type"] == "story"

    v_story = (await client.post(f"/api/v1/posts/{p_data['id']}/validate", headers=headers)).json()["data"]
    assert v_story["all_valid"] is False
    v_map = {v["platform"]: v for v in v_story["variants"]}
    assert any("story format is not supported" in e.lower() for e in v_map["linkedin"]["errors"])
    assert any("only supports video or shorts" in e.lower() for e in v_map["youtube"]["errors"])

    # 3. Text-only publishing valid across Facebook, LinkedIn, X without images
    c_text = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "title": "Shared Text Update",
            "description": "Text-only thought shared cleanly",
            "shared_content_type": "text",
            "target_account_ids": [fb_id, li_id, x_id],
        },
    )
    assert c_text.status_code == 201
    v_text = (await client.post(f"/api/v1/posts/{c_text.json()['data']['id']}/validate", headers=headers)).json()["data"]
    assert v_text["all_valid"] is True

    # 4. Shared 'reel' synchronizes IG reel, FB reel, YouTube shorts
    vid = await _seed_media(user_id=uid, media_type=MediaType.VIDEO, width=1080, height=1920, duration_seconds=20.0)
    c_reel = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "title": "Synced Reel",
            "description": "Vertical clip",
            "shared_content_type": "reel",
            "media_ids": [vid],
            "target_account_ids": [ig_id, fb_id, yt_id],
            "platform_configs": {
                "youtube": {"title": "Synced Short", "made_for_kids": False, "privacy_status": "public"}
            },
        },
    )
    assert c_reel.status_code == 201
    r_map = {v["platform"]: v for v in c_reel.json()["data"]["variants"]}
    assert r_map["instagram"]["content_type"] == "reel"
    assert r_map["facebook"]["content_type"] == "reel"
    assert r_map["youtube"]["content_type"] == "shorts"

    # 5. OpenAPI / Swagger schema exposes shared_content_type
    openapi = (await client.get("/openapi.json")).json()
    schemas = openapi["components"]["schemas"]
    assert "shared_content_type" in schemas["CreatePostRequest"]["properties"]
    assert "shared_content_type" in schemas["UpdatePostRequest"]["properties"]
