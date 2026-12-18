import io
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from app.core.config import get_settings
from app.core.database import Collections, get_db_manager, to_object_id
from app.core.encryption import TokenEncryptor
from app.enums.media import MediaStatus, MediaType
from app.enums.post import PostStatus, PublishJobStatus
from app.enums.social import AccountType, ConnectionStatus, SocialPlatform
from app.integrations.base import PublishOutcome
from app.integrations.instagram.adapter import InstagramAdapter
from app.services.media_processing import resolve_ffmpeg_executable
from app.utils.time import utc_now
from bson import ObjectId
from httpx import AsyncClient
from PIL import Image


def _mock_httpx_resp(
    status_code: int,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = str(payload)
    resp.headers = httpx.Headers(headers or {})
    return resp


async def _seed_ig_account(
    *,
    user_id: str,
    account_type: AccountType,
    username: str,
    platform_account_id: str,
) -> str:
    db = get_db_manager().get_async_db()
    now = utc_now()
    uid = to_object_id(user_id)
    acct_doc = {
        "user_id": uid,
        "platform": SocialPlatform.INSTAGRAM.value,
        "account_type": account_type.value,
        "platform_account_id": platform_account_id,
        "username": username,
        "display_name": username,
        "profile_image_url": None,
        "status": ConnectionStatus.CONNECTED.value,
        "capabilities": {
            "can_publish": True,
            "can_manage_comments": True,
            "can_message": True,
        },
        "scopes": ["instagram_content_publish", "instagram_manage_comments"],
        "token_expires_at": now + timedelta(days=30),
        "last_validated_at": now,
        "last_error": None,
        "created_at": now,
        "updated_at": now,
    }
    res = await db[Collections.SOCIAL_ACCOUNTS].insert_one(acct_doc)
    encryptor = TokenEncryptor()
    await db[Collections.OAUTH_CONNECTIONS].insert_one(
        {
            "user_id": uid,
            "social_account_id": res.inserted_id,
            "platform": SocialPlatform.INSTAGRAM.value,
            "access_token_encrypted": encryptor.encrypt(f"tok_{username}"),
            "refresh_token_encrypted": None,
            "token_expires_at": now + timedelta(days=30),
            "scopes": ["instagram_content_publish", "instagram_manage_comments"],
            "revoked_at": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    return str(res.inserted_id)


async def _seed_media_doc(
    *,
    user_id: str,
    media_type: MediaType = MediaType.IMAGE,
    mime_type: str = "image/jpeg",
    filename: str = "sample.jpg",
    processed_key: str | None = None,
    width: int = 1080,
    height: int = 1080,
    duration_seconds: float | None = None,
    file_size_bytes: int = 120_000,
) -> str:
    db = get_db_manager().get_async_db()
    now = utc_now()
    uid = to_object_id(user_id)
    ext = ".mp4" if media_type == MediaType.VIDEO else ".jpg"
    doc: dict[str, Any] = {
        "user_id": uid,
        "folder_id": None,
        "filename": filename,
        "object_key": f"users/{uid}/media/{ObjectId().binary.hex()}{ext}",
        "thumbnail_key": f"users/{uid}/thumbs/{ObjectId().binary.hex()}.jpg",
        "processed_key": processed_key,
        "media_type": media_type,
        "mime_type": mime_type,
        "file_size_bytes": file_size_bytes,
        "status": MediaStatus.READY,
        "multipart_upload_id": None,
        "width": width,
        "height": height,
        "duration_seconds": duration_seconds,
        "validation_error": None,
        "metadata": {},
        "created_at": now,
        "updated_at": now,
    }
    res = await db[Collections.MEDIA].insert_one(doc)
    return str(res.inserted_id)


def test_instagram_adapter_validate_post_formats_and_media_rules() -> None:
    adapter = InstagramAdapter()
    valid_acct = {
        "username": "brand_ig",
        "status": ConnectionStatus.CONNECTED.value,
        "account_type": AccountType.INSTAGRAM_BUSINESS.value,
        "scopes": ["instagram_content_publish", "instagram_manage_comments"],
    }
    jpeg_media = {
        "media_type": MediaType.IMAGE,
        "mime_type": "image/jpeg",
        "status": "ready",
        "file_size_bytes": 500_000,
        "width": 1080,
        "height": 1080,
    }
    mp4_reel = {
        "media_type": MediaType.VIDEO,
        "mime_type": "video/mp4",
        "status": "ready",
        "file_size_bytes": 4_000_000,
        "width": 1080,
        "height": 1920,
        "duration_seconds": 15.0,
    }

    # 1. Valid JPEG Feed post with numeric location_id and first_comment
    errs, warns = adapter.validate_post(
        variant={
            "post_format": "post",
            "caption": "Fresh drop!",
            "hashtags": ["launch", "launch"],
            "first_comment": "Details in bio!",
            "location": "Hyderabad",
            "location_id": "106377432729842",
        },
        media_items=[jpeg_media],
        account=valid_acct,
    )
    assert errs == []
    assert warns == []

    # 2. PNG without processed_key warns; PNG with processed_key passes silently
    _, png_warns = adapter.validate_post(
        variant={"post_format": "post", "caption": "PNG check"},
        media_items=[{**jpeg_media, "mime_type": "image/png", "processed_key": None}],
        account=valid_acct,
    )
    assert any("JPEG" in w for w in png_warns)

    png_ok_errs, png_ok_warns = adapter.validate_post(
        variant={"post_format": "post", "caption": "Converted PNG"},
        media_items=[{**jpeg_media, "mime_type": "image/png", "processed_key": "users/1/proc.jpg"}],
        account=valid_acct,
    )
    assert png_ok_errs == []
    assert png_ok_warns == []

    # 3. Standalone video under Feed 'post' format must error (v22.0 deprecated VIDEO container)
    vid_post_errs, _ = adapter.validate_post(
        variant={"post_format": "post", "caption": "Video in post"},
        media_items=[mp4_reel],
        account=valid_acct,
    )
    assert any("do not support standalone videos" in e for e in vid_post_errs)

    # 4. Carousel >10 items rejected; 2 mixed items accepted
    car_ok_errs, _ = adapter.validate_post(
        variant={"post_format": "post", "caption": "Carousel"},
        media_items=[jpeg_media, mp4_reel],
        account=valid_acct,
    )
    assert car_ok_errs == []

    too_many_errs, _ = adapter.validate_post(
        variant={"post_format": "post", "caption": "Too big"},
        media_items=[jpeg_media] * 11,
        account=valid_acct,
    )
    assert any("at most 10 items" in e for e in too_many_errs)

    # 5. Reel validation: valid MP4 passes; image-only or <3s duration fails; landscape warns
    reel_errs, reel_warns = adapter.validate_post(
        variant={"post_format": "reel", "caption": "Reel time"},
        media_items=[mp4_reel],
        account=valid_acct,
    )
    assert reel_errs == []
    assert reel_warns == []

    reel_img_errs, _ = adapter.validate_post(
        variant={"post_format": "reel", "caption": "Wrong media"},
        media_items=[jpeg_media],
        account=valid_acct,
    )
    assert any("require exactly 1 video" in e for e in reel_img_errs)

    reel_short_errs, reel_land_warns = adapter.validate_post(
        variant={"post_format": "reel", "caption": "Too short"},
        media_items=[{**mp4_reel, "duration_seconds": 1.8, "width": 1920, "height": 1080}],
        account=valid_acct,
    )
    assert any("between 3 seconds and 15 minutes" in e for e in reel_short_errs)
    assert any("portrait" in w for w in reel_land_warns)

    # 6. Story validation: 1 item passes; caption/location triggers warning; 2 items or >60s fails
    story_errs, story_warns = adapter.validate_post(
        variant={"post_format": "story", "caption": "Ignored caption"},
        media_items=[jpeg_media],
        account=valid_acct,
    )
    assert story_errs == []
    assert any("Stories Graph API does not attach feed captions" in w for w in story_warns)

    story_multi_errs, _ = adapter.validate_post(
        variant={"post_format": "story", "caption": ""},
        media_items=[jpeg_media, jpeg_media],
        account=valid_acct,
    )
    assert any("exactly 1 image or 1 video per Story" in e for e in story_multi_errs)

    story_long_errs, _ = adapter.validate_post(
        variant={"post_format": "story", "caption": ""},
        media_items=[{**mp4_reel, "duration_seconds": 75.0}],
        account=valid_acct,
    )
    assert any("60 seconds or less" in e for e in story_long_errs)

    # 7. Missing scope & non-numeric location_id & >2200 chars checks
    bad_scope_errs, bad_loc_warns = adapter.validate_post(
        variant={
            "post_format": "post",
            "caption": "X" * 2205,
            "first_comment": "Comment",
            "location": "Mumbai, India",
            "location_id": "not-numeric",
        },
        media_items=[jpeg_media],
        account={
            **valid_acct,
            "scopes": ["instagram_basic"],
        },
    )
    assert any("instagram_content_publish" in e for e in bad_scope_errs)
    assert any("instagram_manage_comments" in e for e in bad_scope_errs)
    assert any("2200 characters" in e for e in bad_scope_errs)
    assert any("numeric Facebook Place Page ID" in e for e in bad_scope_errs)
    assert bad_loc_warns == []


def test_instagram_adapter_publish_sync_formats_first_comment_and_analytics() -> None:
    adapter = InstagramAdapter()
    account = {"platform_account_id": "178414000001"}
    image_item = {
        "media_type": MediaType.IMAGE,
        "download_url": "https://cdn.example.com/photo.jpg",
    }
    video_item = {
        "media_type": MediaType.VIDEO,
        "download_url": "https://cdn.example.com/reel.mp4",
    }

    # 1. Feed image + location_id + alt_text + permalink + first_comment
    post_calls: list[tuple[str, dict[str, Any]]] = []

    def _post_feed(self: Any, url: str, **kwargs: Any) -> MagicMock:
        data = dict(kwargs.get("data", {}))
        post_calls.append((url, data))
        if url.endswith("/media"):
            return _mock_httpx_resp(200, {"id": "cont_img_1"})
        if url.endswith("/media_publish"):
            return _mock_httpx_resp(200, {"id": "ig_media_1"}, headers={"x-fb-trace-id": "tr_1"})
        if url.endswith("/comments"):
            return _mock_httpx_resp(200, {"id": "ig_cmt_1"})
        raise AssertionError(f"Unexpected POST {url}")

    def _get_feed(self: Any, url: str, **kwargs: Any) -> MagicMock:
        return _mock_httpx_resp(200, {"id": "ig_media_1", "permalink": "https://www.instagram.com/p/ABC123/"})

    with patch("httpx.Client.post", new=_post_feed), patch("httpx.Client.get", new=_get_feed):
        out = adapter.publish_post_sync(
            access_token="ig_tok_1",
            account=account,
            snapshot={
                "post_format": "post",
                "caption": "Sunrise shot",
                "hashtags": ["nature", "nature"],
                "alt_text": "Orange horizon",
                "location_id": "106377432729842",
                "first_comment": "Shot on 35mm!",
            },
            uploaded_media=[image_item],
        )

    assert out.success is True
    assert out.external_post_id == "ig_media_1"
    assert out.external_post_url == "https://www.instagram.com/p/ABC123/"
    assert out.creation_id == "cont_img_1"
    assert out.extra["first_comment_status"] == "published"
    assert out.extra["first_comment_id"] == "ig_cmt_1"
    container_payload = post_calls[0][1]
    assert container_payload["location_id"] == "106377432729842"
    assert container_payload["alt_text"] == "Orange horizon"
    assert container_payload["caption"] == "Sunrise shot\n\n#nature"

    # 2. First comment failure still leaves main publish success=True
    def _post_cmt_fail(self: Any, url: str, **kwargs: Any) -> MagicMock:
        if url.endswith("/media"):
            return _mock_httpx_resp(200, {"id": "cont_reel_1"})
        if url.endswith("/media_publish"):
            return _mock_httpx_resp(200, {"id": "ig_reel_1"})
        if url.endswith("/comments"):
            return _mock_httpx_resp(403, {"error": {"message": "Permission missing", "code": 200}})
        raise AssertionError(f"Unexpected POST {url}")

    def _get_reel(self: Any, url: str, **kwargs: Any) -> MagicMock:
        if "cont_reel_1" in url:
            return _mock_httpx_resp(200, {"status_code": "FINISHED"})
        return _mock_httpx_resp(200, {"id": "ig_reel_1", "permalink": "https://www.instagram.com/reel/R1/"})

    with patch("httpx.Client.post", new=_post_cmt_fail), patch("httpx.Client.get", new=_get_reel):
        reel_out = adapter.publish_post_sync(
            access_token="ig_tok_1",
            account=account,
            snapshot={
                "post_format": "reel",
                "caption": "New Reel",
                "share_to_feed": False,
                "first_comment": "Wait for the ending!",
            },
            uploaded_media=[video_item],
        )

    assert reel_out.success is True
    assert reel_out.external_post_id == "ig_reel_1"
    assert reel_out.extra["first_comment_status"] == "failed"
    assert "Permission missing" in (reel_out.extra.get("first_comment_error") or "")

    # 3. Story publish uses STORIES container without caption/location and skips permalink fetch
    story_calls: list[dict[str, Any]] = []

    def _post_story(self: Any, url: str, **kwargs: Any) -> MagicMock:
        data = dict(kwargs.get("data", {}))
        story_calls.append(data)
        if url.endswith("/media"):
            return _mock_httpx_resp(200, {"id": "cont_story_1"})
        if url.endswith("/media_publish"):
            return _mock_httpx_resp(200, {"id": "ig_story_1"})
        raise AssertionError(f"Unexpected POST {url}")

    def _get_story(self: Any, url: str, **kwargs: Any) -> MagicMock:
        return _mock_httpx_resp(200, {"status_code": "FINISHED"})

    with patch("httpx.Client.post", new=_post_story), patch("httpx.Client.get", new=_get_story):
        story_out = adapter.publish_post_sync(
            access_token="ig_tok_1",
            account=account,
            snapshot={
                "post_format": "story",
                "caption": "Should not send caption",
                "first_comment": "Should not send comment",
                "location_id": "123456",
            },
            uploaded_media=[image_item],
        )

    assert story_out.success is True
    assert story_out.external_post_id == "ig_story_1"
    assert story_out.external_post_url is None
    assert story_calls[0]["media_type"] == "STORIES"
    assert "caption" not in story_calls[0]
    assert "location_id" not in story_calls[0]
    assert len(story_calls) == 2

    # 4. Timeout on media_publish returns ambiguous=True
    def _post_timeout(self: Any, url: str, **kwargs: Any) -> MagicMock:
        if url.endswith("/media"):
            return _mock_httpx_resp(200, {"id": "cont_timeout_1"})
        raise httpx.ReadTimeout("Timed out on media_publish")

    with patch("httpx.Client.post", new=_post_timeout):
        timeout_out = adapter.publish_post_sync(
            access_token="ig_tok_1",
            account=account,
            snapshot={"post_format": "post", "caption": "Timeout check"},
            uploaded_media=[image_item],
        )

    assert timeout_out.success is False
    assert timeout_out.ambiguous is True
    assert timeout_out.creation_id == "cont_timeout_1"
    assert timeout_out.error_code == "PROVIDER_RESPONSE_LOST"


@pytest.mark.asyncio
async def test_instagram_v22_analytics_views_metric() -> None:
    adapter = InstagramAdapter()

    async def _mock_get(self: Any, url: str, **kwargs: Any) -> MagicMock:
        if url.endswith("/insights"):
            assert kwargs["params"]["metric"] == "views,reach,shares"
            return _mock_httpx_resp(
                200,
                {
                    "data": [
                        {"name": "views", "values": [{"value": 1400}]},
                        {"name": "reach", "values": [{"value": 980}]},
                        {"name": "shares", "values": [{"value": 19}]},
                    ]
                },
            )
        return _mock_httpx_resp(200, {"like_count": 120, "comments_count": 14})

    with patch("httpx.AsyncClient.get", new=_mock_get):
        analytics = await adapter.fetch_analytics(
            access_token="ig_tok_1",
            account={"platform_account_id": "178414000001"},
            external_post_id="ig_media_1",
        )

    assert analytics.supported is True
    assert analytics.views == 1400
    assert analytics.reach == 980
    assert analytics.shares == 19
    assert analytics.engagement == 153


@pytest.mark.asyncio
async def test_multi_account_instagram_workflow_partial_retry_schedule_and_isolation(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    owner = await verified_user_factory(email="ig_owner@example.com")
    intruder = await verified_user_factory(email="ig_intruder@example.com")
    headers = owner["headers"]
    uid = owner["user"]["id"]

    ig_a = await _seed_ig_account(
        user_id=uid,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="thesocialsphere.wwi",
        platform_account_id="17841400000001",
    )
    ig_b = await _seed_ig_account(
        user_id=uid,
        account_type=AccountType.INSTAGRAM_CREATOR,
        username="boppudi.wwi",
        platform_account_id="17841400000002",
    )

    # Confirm both IG accounts are listed independently
    conns_resp = await client.get("/api/v1/connections", headers=headers)
    assert conns_resp.status_code == 200
    ig_conns = [c for c in conns_resp.json()["data"] if c["platform"] == "instagram"]
    assert {c["id"] for c in ig_conns} == {ig_a, ig_b}
    assert {c["username"] for c in ig_conns} == {"thesocialsphere.wwi", "boppudi.wwi"}

    # Seed PNG with processed_key + check /api/v1/media download_url hydration
    img_id = await _seed_media_doc(
        user_id=uid,
        media_type=MediaType.IMAGE,
        mime_type="image/png",
        filename="launch.png",
        processed_key=f"users/{uid}/processed/launch.jpg",
    )
    media_list = await client.get("/api/v1/media", headers=headers)
    assert media_list.status_code == 200
    m_item = media_list.json()["data"]["items"][0]
    assert isinstance(m_item["download_url"], str)
    assert m_item["download_url"].startswith("https://")
    assert m_item["thumbnail_url"] is not None

    # Create post targeting BOTH Instagram accounts with format, first_comment, location_id
    create_resp = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "title": "Dual IG Launch",
            "description": "Same campaign to two accounts",
            "media_ids": [img_id],
            "target_account_ids": [ig_a, ig_b],
            "post_format": "post",
            "first_comment": "First comment here!",
            "location": "Bengaluru, India",
            "location_id": "106377432729842",
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    post = create_resp.json()["data"]
    post_id = post["id"]
    assert len(post["variants"]) == 2
    assert post["post_format"] == "post"
    assert post["first_comment"] == "First comment here!"
    assert post["location_id"] == "106377432729842"

    # Cross-user isolation checks (intruder cannot read, publish, retry, or target owner's accounts)
    assert (await client.get(f"/api/v1/posts/{post_id}", headers=intruder["headers"])).status_code == 404
    assert (
        await client.post(
            f"/api/v1/posts/{post_id}/publish",
            headers=intruder["headers"],
            json={"confirm_publish": True},
        )
    ).status_code == 404
    assert (
        await client.post(
            "/api/v1/posts",
            headers=intruder["headers"],
            json={
                "title": "Hijack",
                "description": "Try targeting victim IG",
                "media_ids": [img_id],
                "target_account_ids": [ig_a],
            },
        )
    ).status_code in (403, 404, 422)

    # Preview returns both variants independently with format & capabilities metadata
    previews_resp = await client.get(f"/api/v1/posts/{post_id}/previews", headers=headers)
    assert previews_resp.status_code == 200
    previews = previews_resp.json()["data"]
    assert len(previews) == 2
    assert {p["connected_account"]["id"] for p in previews} == {ig_a, ig_b}
    assert all(p["post_format"] == "post" for p in previews)
    assert all(p["first_comment_supported"] is True for p in previews)
    assert all(p["location_supported"] is True for p in previews)

    # Multi-account publish: Account A succeeds, Account B fails -> PARTIALLY_PUBLISHED
    calls_by_acct: dict[str, int] = {}
    used_media_urls: list[str] = []

    def _publish_partial(
        self: Any,
        *,
        access_token: str,
        account: dict[str, Any],
        snapshot: dict[str, Any],
        uploaded_media: list[dict[str, Any]],
    ) -> PublishOutcome:
        uname = account["username"]
        calls_by_acct[uname] = calls_by_acct.get(uname, 0) + 1
        used_media_urls.append(str(uploaded_media[0]["download_url"]))
        if uname == "thesocialsphere.wwi":
            return PublishOutcome(
                success=True,
                external_post_id="ig_post_alpha",
                external_post_url="https://www.instagram.com/p/ALPHA/",
                creation_id="cont_alpha",
                http_status=200,
                extra={
                    "post_format": "post",
                    "first_comment_status": "published",
                    "first_comment_id": "cmt_alpha",
                },
            )
        return PublishOutcome(
            success=False,
            retryable=False,
            error_code="INSTAGRAM_RATE_LIMITED",
            error_message="Simulated transient error on boppudi.wwi",
        )

    with patch("app.integrations.instagram.adapter.InstagramAdapter.publish_post_sync", new=_publish_partial):
        pub_resp = await client.post(
            f"/api/v1/posts/{post_id}/publish",
            headers=headers,
            json={
                "confirm_publish": True,
                "expected_version": post["version"],
                "idempotency_key": "ig-dual-publish-1",
            },
        )
        assert pub_resp.status_code == 202, pub_resp.text

    assert calls_by_acct == {"thesocialsphere.wwi": 1, "boppudi.wwi": 1}
    # Snapshot should resolve processed_key JPEG derivative when available
    assert all("processed/launch.jpg" in u for u in used_media_urls)

    st = (await client.get(f"/api/v1/posts/{post_id}/status", headers=headers)).json()["data"]
    assert st["post_status"] == PostStatus.PARTIALLY_PUBLISHED.value
    assert st["completed_jobs"] == 1
    assert st["failed_jobs"] == 1
    by_acct = {j["social_account_id"]: j for j in st["jobs"]}
    assert by_acct[ig_a]["status"] == PublishJobStatus.PUBLISHED.value
    assert by_acct[ig_a]["account_username"] == "thesocialsphere.wwi"
    assert by_acct[ig_a]["first_comment_status"] == "published"
    assert by_acct[ig_b]["status"] == PublishJobStatus.FAILED.value
    assert by_acct[ig_b]["account_username"] == "boppudi.wwi"

    # Re-calling /publish on PARTIALLY_PUBLISHED must be rejected cleanly with 409
    dup_pub = await client.post(
        f"/api/v1/posts/{post_id}/publish",
        headers=headers,
        json={"confirm_publish": True, "idempotency_key": "ig-dual-publish-2"},
    )
    assert dup_pub.status_code == 409

    # Retry failed account ONLY -> thesocialsphere.wwi MUST NOT be republished
    def _publish_retry(
        self: Any,
        *,
        access_token: str,
        account: dict[str, Any],
        snapshot: dict[str, Any],
        uploaded_media: list[dict[str, Any]],
    ) -> PublishOutcome:
        uname = account["username"]
        calls_by_acct[uname] = calls_by_acct.get(uname, 0) + 1
        return PublishOutcome(
            success=True,
            external_post_id="ig_post_beta",
            external_post_url="https://www.instagram.com/p/BETA/",
            creation_id="cont_beta",
            http_status=200,
            extra={"post_format": "post"},
        )

    with patch("app.integrations.instagram.adapter.InstagramAdapter.publish_post_sync", new=_publish_retry):
        retry_resp = await client.post(f"/api/v1/posts/{post_id}/retry", headers=headers)
        assert retry_resp.status_code == 202, retry_resp.text

    assert calls_by_acct == {"thesocialsphere.wwi": 1, "boppudi.wwi": 2}
    final_st = (await client.get(f"/api/v1/posts/{post_id}/status", headers=headers)).json()["data"]
    assert final_st["post_status"] == PostStatus.PUBLISHED.value

    # Scheduling an Instagram Reel + rescheduling + due worker pickup
    vid_id = await _seed_media_doc(
        user_id=uid,
        media_type=MediaType.VIDEO,
        mime_type="video/mp4",
        filename="reel.mp4",
        width=1080,
        height=1920,
        duration_seconds=18.0,
        file_size_bytes=5_000_000,
    )
    sched_post_resp = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "title": "Scheduled Reel",
            "description": "Vertical video",
            "media_ids": [vid_id],
            "target_account_ids": [ig_a],
            "post_format": "reel",
            "share_to_feed": False,
        },
    )
    assert sched_post_resp.status_code == 201
    sched_post = sched_post_resp.json()["data"]
    sched_post_id = sched_post["id"]

    future_time = (utc_now() + timedelta(hours=3)).isoformat()
    sched_resp = await client.post(
        f"/api/v1/scheduling/posts/{sched_post_id}",
        headers=headers,
        json={
            "scheduled_at": future_time,
            "timezone": "Asia/Kolkata",
            "expected_version": sched_post["version"],
            "confirm_schedule": True,
        },
    )
    assert sched_resp.status_code == 200, sched_resp.text
    sched_data = sched_resp.json()["data"]
    assert sched_data["display_timezone"] == "Asia/Kolkata"
    assert (sched_data["scheduled_at_ist"] or "").endswith("IST")

    # Reschedule works while pending (uses refreshed post version)
    latest_sched_post = (await client.get(f"/api/v1/posts/{sched_post_id}", headers=headers)).json()["data"]
    resched_resp = await client.patch(
        f"/api/v1/scheduling/posts/{sched_post_id}/reschedule",
        headers=headers,
        json={
            "scheduled_at": (utc_now() + timedelta(hours=5)).isoformat(),
            "timezone": "Asia/Kolkata",
            "expected_version": latest_sched_post["version"],
        },
    )
    assert resched_resp.status_code == 200, resched_resp.text


@pytest.mark.asyncio
async def test_direct_media_upload_for_instagram_jpeg_and_png_derivative(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="ig_upload_direct@example.com")
    headers = user["headers"]

    png_buf = io.BytesIO()
    Image.new("RGBA", (640, 640), color=(220, 40, 120, 255)).save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()

    stored_keys: list[tuple[str, str]] = []

    async def _fake_put(*, object_key: str, data: bytes, content_type: str) -> None:
        stored_keys.append((object_key, content_type))

    with patch(
        "app.services.storage_service.R2StorageService.put_object_bytes",
        new=AsyncMock(side_effect=_fake_put),
    ):
        resp = await client.post(
            "/api/v1/media/upload",
            headers=headers,
            data={"media_type": "image"},
            files={"file": ("promo.png", png_bytes, "image/png")},
        )

    assert resp.status_code == 201, resp.text
    media_out = resp.json()["data"]
    assert media_out["mime_type"] == "image/png"
    assert media_out["width"] == 640
    assert media_out["height"] == 640
    assert isinstance(media_out["download_url"], str) and media_out["download_url"].startswith("https://")
    assert isinstance(media_out["thumbnail_url"], str) and media_out["thumbnail_url"].startswith("https://")
    # Original PNG + JPEG thumbnail + full-res JPEG derivative uploaded
    assert len(stored_keys) == 3
    assert any("/processed/" in k and ct == "image/jpeg" for k, ct in stored_keys)


@pytest.mark.asyncio
async def test_publish_dispatch_dev_fallback_when_celery_worker_offline(
    verified_user_factory: Any,
) -> None:
    from app.core.config import Settings
    from app.core.redis import get_redis_manager
    from app.services.publish_service import (
        PublishService,
        _execute_publish_job_in_dev_thread,
    )
    from app.workers.celery_app import celery_app

    db = get_db_manager().get_async_db()
    redis_mgr = get_redis_manager()
    job_id = ObjectId()
    outbox_entry = [{"_id": ObjectId(), "job_id": job_id}]

    # 1. Test env / eager mode: always uses Celery .delay(), never dev fallback
    test_svc = PublishService(db=db, redis_mgr=redis_mgr, settings=Settings(APP_ENV="test"))
    test_svc.outbox.mark_dispatched = AsyncMock()  # type: ignore[method-assign]
    with (
        patch("app.workers.publish_tasks.execute_publish_job.delay") as mock_delay,
        patch("app.services.publish_service._schedule_dev_publish_thread") as mock_dev,
    ):
        await test_svc._dispatch_outbox_entries(outbox_entry)
    mock_delay.assert_called_once_with(str(job_id))
    mock_dev.assert_not_called()

    # 2. Dev mode with worker online: uses Celery .delay()
    dev_settings = Settings(APP_ENV="development", CELERY_TASK_ALWAYS_EAGER=False)
    dev_svc = PublishService(db=db, redis_mgr=redis_mgr, settings=dev_settings)
    dev_svc.outbox.mark_dispatched = AsyncMock()  # type: ignore[method-assign]
    with (
        patch.object(celery_app.control, "ping", return_value=[{"celery@dev": {"ok": "pong"}}]),
        patch("app.workers.publish_tasks.execute_publish_job.delay") as mock_delay,
        patch("app.services.publish_service._schedule_dev_publish_thread") as mock_dev,
    ):
        await dev_svc._dispatch_outbox_entries(outbox_entry)
    mock_delay.assert_called_once_with(str(job_id))
    mock_dev.assert_not_called()

    # 3. Dev mode with zero active workers: falls back to background thread execution
    with (
        patch.object(celery_app.control, "ping", return_value=[]),
        patch("app.workers.publish_tasks.execute_publish_job.delay") as mock_delay,
        patch("app.services.publish_service._schedule_dev_publish_thread") as mock_dev,
    ):
        await dev_svc._dispatch_outbox_entries(outbox_entry)
    mock_delay.assert_not_called()
    mock_dev.assert_called_once_with(str(job_id))

    # 4. Bounded direct-thread execution stops cleanly after retry exhaustion (no Retry leak)
    user = await verified_user_factory(email="ig_dev_fallback_retry@example.com")
    uid_str = user["user"]["id"]
    uid = to_object_id(uid_str)
    ig_id_str = await _seed_ig_account(
        user_id=uid_str,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="dev_ig",
        platform_account_id="17841990001",
    )
    media_id_str = await _seed_media_doc(user_id=uid_str, filename="square.jpg")
    ig_id = ObjectId(ig_id_str)
    media_id = ObjectId(media_id_str)
    post_id = ObjectId()
    retry_job_id = ObjectId()
    op_id = "op_dev_retry_test"
    now = utc_now()
    await db[Collections.POSTS].insert_one(
        {
            "_id": post_id,
            "user_id": uid,
            "caption": "Dev retry test",
            "status": PostStatus.PUBLISHING,
            "latest_operation_id": op_id,
            "media_ids": [media_id],
            "target_account_ids": [ig_id],
            "created_at": now,
            "updated_at": now,
        }
    )
    await db[Collections.PUBLISH_JOBS].insert_one(
        {
            "_id": retry_job_id,
            "user_id": uid,
            "post_id": post_id,
            "operation_id": op_id,
            "social_account_id": ig_id,
            "platform": SocialPlatform.INSTAGRAM,
            "status": PublishJobStatus.QUEUED,
            "attempt_count": 0,
            "max_attempts": 2,
            "lease_expires_at": None,
            "snapshot": {
                "caption": "Dev retry test",
                "media_objects": [
                    {
                        "id": str(media_id),
                        "object_key": f"users/{uid}/media/square.jpg",
                        "media_type": MediaType.IMAGE.value,
                        "mime_type": "image/jpeg",
                        "file_size_bytes": 4096,
                        "filename": "square.jpg",
                    }
                ],
                "post_format": "post",
                "username": "dev_ig",
            },
            "created_at": now,
            "updated_at": now,
        }
    )

    prev_eager = celery_app.conf.task_always_eager
    celery_app.conf.task_always_eager = False
    try:
        with (
            patch(
                "app.services.token_service.TokenService.get_valid_access_token_sync",
                return_value="tok_ig_dev",
            ),
            patch(
                "app.services.storage_service.R2StorageService.is_configured",
                return_value=True,
            ),
            patch(
                "app.services.storage_service.R2StorageService.create_presigned_get_url_sync",
                return_value="https://r2.example.com/square.jpg",
            ),
            patch(
                "app.integrations.instagram.adapter.InstagramAdapter.publish_post_sync",
                return_value=PublishOutcome(
                    success=False,
                    retryable=True,
                    error_code="HTTP_500",
                    error_message="Transient Meta error",
                    retry_after_seconds=1,
                ),
            ),
            patch("app.services.publish_service.time.sleep") as mock_sleep,
        ):
            _execute_publish_job_in_dev_thread(str(retry_job_id))
    finally:
        celery_app.conf.task_always_eager = prev_eager

    mock_sleep.assert_any_call(1)
    final_job = await db[Collections.PUBLISH_JOBS].find_one({"_id": retry_job_id})
    assert final_job is not None
    assert final_job["status"] == PublishJobStatus.FAILED
    assert final_job["attempt_count"] == 2
    assert final_job["error_code"] == "HTTP_500"


def _build_rgba_png_bytes(width: int = 800, height: int = 600) -> bytes:
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    for x in range(120, 680):
        for y in range(100, 500):
            img.putpixel((x, y), (220, 40, 120, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _build_r2_local_mock(r2_store: dict[str, bytes], tmp_dir: Any) -> dict[str, Any]:
    local_paths: dict[str, str] = {}

    def _sync_local_path(object_key: str, data: bytes) -> str:
        safe_name = object_key.replace("/", "_")
        target = tmp_dir / safe_name
        target.write_bytes(data)
        local_paths[object_key] = str(target)
        return str(target)

    async def _put_url(
        self: Any, *, object_key: str, content_type: str, expires_in: int | None = None
    ) -> str:
        return f"https://r2.test/{object_key}"

    async def _get_url(self: Any, object_key: str, *, expires_in: int | None = None) -> str:
        if object_key in local_paths:
            return local_paths[object_key]
        if object_key in r2_store and object_key.endswith(".mp4"):
            return _sync_local_path(object_key, r2_store[object_key])
        return f"https://r2.test/{object_key}"

    def _get_url_sync(self: Any, object_key: str, *, expires_in: int | None = None) -> str:
        if object_key in local_paths:
            return local_paths[object_key]
        if object_key in r2_store and object_key.endswith(".mp4"):
            return _sync_local_path(object_key, r2_store[object_key])
        return f"https://r2.test/{object_key}"

    async def _head_obj(self: Any, object_key: str) -> dict[str, Any]:
        return {"ContentLength": len(r2_store[object_key])}

    async def _get_bytes(self: Any, object_key: str, *, byte_range: str | None = None) -> bytes:
        data = r2_store[object_key]
        if byte_range and byte_range.startswith("bytes=0-"):
            end = int(byte_range.split("-")[1])
            return data[: end + 1]
        return data

    def _get_bytes_sync(self: Any, object_key: str, *, byte_range: str | None = None) -> bytes:
        data = r2_store[object_key]
        if byte_range and byte_range.startswith("bytes=0-"):
            end = int(byte_range.split("-")[1])
            return data[: end + 1]
        return data

    async def _put_bytes(self: Any, *, object_key: str, data: bytes, content_type: str) -> None:
        r2_store[object_key] = data
        if object_key.endswith(".mp4"):
            _sync_local_path(object_key, data)

    def _put_bytes_sync(self: Any, *, object_key: str, data: bytes, content_type: str) -> None:
        r2_store[object_key] = data
        if object_key.endswith(".mp4"):
            _sync_local_path(object_key, data)

    def _upload_file_sync(
        self: Any, *, object_key: str, file_path: str, content_type: str
    ) -> None:
        data = Path(file_path).read_bytes()
        r2_store[object_key] = data
        if object_key.endswith(".mp4"):
            _sync_local_path(object_key, data)

    async def _del_obj(self: Any, object_key: str) -> None:
        r2_store.pop(object_key, None)
        local_paths.pop(object_key, None)

    return {
        "put_url": _put_url,
        "get_url": _get_url,
        "get_url_sync": _get_url_sync,
        "head_obj": _head_obj,
        "get_bytes": _get_bytes,
        "get_bytes_sync": _get_bytes_sync,
        "put_bytes": _put_bytes,
        "put_bytes_sync": _put_bytes_sync,
        "upload_file_sync": _upload_file_sync,
        "del_obj": _del_obj,
    }


@pytest.mark.asyncio
async def test_instagram_image_transform_crop_rotate_alpha_and_non_destructive_original(
    client: AsyncClient, verified_user_factory: Any, tmp_path: Any
) -> None:
    user = await verified_user_factory(email="ig_img_edit@example.com")
    headers = user["headers"]
    png_bytes = _build_rgba_png_bytes(800, 600)
    r2_store: dict[str, bytes] = {}
    m = _build_r2_local_mock(r2_store, tmp_path)

    with (
        patch("app.services.storage_service.R2StorageService.create_presigned_put_url", new=m["put_url"]),
        patch("app.services.storage_service.R2StorageService.create_presigned_get_url", new=m["get_url"]),
        patch("app.services.storage_service.R2StorageService.create_presigned_get_url_sync", new=m["get_url_sync"]),
        patch("app.services.storage_service.R2StorageService.head_object", new=m["head_obj"]),
        patch("app.services.storage_service.R2StorageService.get_object_bytes", new=m["get_bytes"]),
        patch("app.services.storage_service.R2StorageService.get_object_bytes_sync", new=m["get_bytes_sync"]),
        patch("app.services.storage_service.R2StorageService.put_object_bytes", new=m["put_bytes"]),
        patch("app.services.storage_service.R2StorageService.put_object_bytes_sync", new=m["put_bytes_sync"]),
        patch("app.services.storage_service.R2StorageService.upload_file_sync", new=m["upload_file_sync"]),
        patch("app.services.storage_service.R2StorageService.delete_object", new=m["del_obj"]),
    ):
        init_res = await client.post(
            "/api/v1/media/upload-url",
            headers=headers,
            json={
                "filename": "transparent-logo.png",
                "content_type": "image/png",
                "file_size_bytes": len(png_bytes),
                "media_type": "image",
            },
        )
        assert init_res.status_code == 200, init_res.text
        orig_id = init_res.json()["data"]["media_id"]
        orig_key = init_res.json()["data"]["object_key"]
        r2_store[orig_key] = png_bytes

        comp = await client.post(
            "/api/v1/media/upload-complete",
            headers=headers,
            json={"media_id": orig_id},
        )
        assert comp.status_code == 200, comp.text
        orig_out = comp.json()["data"]
        assert orig_out["width"] == 800
        assert orig_out["height"] == 600
        # Initial transparent PNG produces a white-background JPEG derivative
        db = get_db_manager().get_async_db()
        orig_doc = await db[Collections.MEDIA].find_one({"_id": ObjectId(orig_id)})
        assert orig_doc is not None
        proc_key = orig_doc["processed_key"]
        assert proc_key and proc_key in r2_store
        assert orig_out["download_url"].startswith("https://r2.test/")
        with Image.open(io.BytesIO(r2_store[proc_key])) as proc_img:
            assert proc_img.mode == "RGB"
            # Corner pixel was transparent -> must be composited onto near-white, not black
            px = proc_img.getpixel((5, 5))
            assert isinstance(px, tuple) and len(px) >= 3
            r_px, g_px, b_px = px[0], px[1], px[2]
            assert r_px >= 245 and g_px >= 245 and b_px >= 245

        # Invalid crop rejected
        bad_tr = await client.post(
            f"/api/v1/media/{orig_id}/transform",
            headers=headers,
            json={
                "aspect_ratio": "4:5",
                "crop_x": 0.1,
                "crop_y": 0.1,
                "crop_width": 0.0,
                "crop_height": 0.5,
                "rotation": 90,
            },
        )
        assert bad_tr.status_code == 422

        # Square Original transform preserves 1:1 square proportions without 16:9 cropping
        sq_bytes = _build_rgba_png_bytes(1080, 1080)
        sq_init = await client.post(
            "/api/v1/media/upload-url",
            headers=headers,
            json={
                "filename": "qr-square.png",
                "content_type": "image/png",
                "file_size_bytes": len(sq_bytes),
                "media_type": "image",
            },
        )
        sq_id = sq_init.json()["data"]["media_id"]
        r2_store[sq_init.json()["data"]["object_key"]] = sq_bytes
        await client.post("/api/v1/media/upload-complete", headers=headers, json={"media_id": sq_id})
        sq_tr = await client.post(
            f"/api/v1/media/{sq_id}/transform",
            headers=headers,
            json={"target_platform": "instagram", "post_format": "post", "aspect_ratio": "original"},
        )
        assert sq_tr.status_code == 200, sq_tr.text
        sq_derived = sq_tr.json()["data"]["processed_media"]
        assert sq_derived["width"] == sq_derived["height"] == 1080

        # Transform -> 4:5 portrait crop + 90-degree rotation + zoom
        tr_res = await client.post(
            f"/api/v1/media/{orig_id}/transform",
            headers=headers,
            json={
                "target_platform": "instagram",
                "post_format": "post",
                "aspect_ratio": "4:5",
                "crop_x": 0.05,
                "crop_y": 0.05,
                "crop_width": 0.8,
                "crop_height": 0.9,
                "zoom": 1.25,
                "rotation": 90,
            },
        )
        assert tr_res.status_code == 200, tr_res.text
        job_data = tr_res.json()["data"]
        assert job_data["status"] == "ready"
        derived = job_data["processed_media"]
        assert derived is not None
        assert derived["id"] != orig_id
        assert derived["source_media_id"] == orig_id
        assert derived["width"] > 0 and derived["height"] > 0
        ratio = derived["width"] / derived["height"]
        assert 0.78 <= ratio <= 0.82
        # Original PNG bytes remain completely untouched in R2
        assert r2_store[orig_key] == png_bytes


def _synthesize_test_mp4(tmp_dir: Path) -> bytes:
    ffmpeg_exe = resolve_ffmpeg_executable(get_settings())
    assert ffmpeg_exe is not None, "Bundled or system FFmpeg must be available"

    src_mp4 = tmp_dir / "synthetic_6s.mp4"
    gen = subprocess.run(  # noqa: S603
        [
            ffmpeg_exe,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=royalblue:s=640x480:d=6:r=24",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=stereo:d=6",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(src_mp4),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert gen.returncode == 0 and src_mp4.is_file(), gen.stderr
    return src_mp4.read_bytes()


@pytest.mark.asyncio
async def test_instagram_video_metadata_trim_extract_frame_and_job_lifecycle(
    client: AsyncClient, verified_user_factory: Any, tmp_path: Any
) -> None:
    mp4_bytes = _synthesize_test_mp4(tmp_path)

    user = await verified_user_factory(email="ig_vid_edit@example.com")
    intruder = await verified_user_factory(email="ig_vid_intruder@example.com")
    headers = user["headers"]
    r2_store: dict[str, bytes] = {}
    m = _build_r2_local_mock(r2_store, tmp_path)

    with (
        patch("app.services.storage_service.R2StorageService.create_presigned_put_url", new=m["put_url"]),
        patch("app.services.storage_service.R2StorageService.create_presigned_get_url", new=m["get_url"]),
        patch("app.services.storage_service.R2StorageService.create_presigned_get_url_sync", new=m["get_url_sync"]),
        patch("app.services.storage_service.R2StorageService.head_object", new=m["head_obj"]),
        patch("app.services.storage_service.R2StorageService.get_object_bytes", new=m["get_bytes"]),
        patch("app.services.storage_service.R2StorageService.get_object_bytes_sync", new=m["get_bytes_sync"]),
        patch("app.services.storage_service.R2StorageService.put_object_bytes", new=m["put_bytes"]),
        patch("app.services.storage_service.R2StorageService.put_object_bytes_sync", new=m["put_bytes_sync"]),
        patch("app.services.storage_service.R2StorageService.upload_file_sync", new=m["upload_file_sync"]),
        patch("app.services.storage_service.R2StorageService.delete_object", new=m["del_obj"]),
    ):
        init_v = await client.post(
            "/api/v1/media/upload-url",
            headers=headers,
            json={
                "filename": "reel-source.mp4",
                "content_type": "video/mp4",
                "file_size_bytes": len(mp4_bytes),
                "media_type": "video",
            },
        )
        assert init_v.status_code == 200, init_v.text
        vid_id = init_v.json()["data"]["media_id"]
        vid_key = init_v.json()["data"]["object_key"]
        r2_store[vid_key] = mp4_bytes

        comp_v = await client.post(
            "/api/v1/media/upload-complete",
            headers=headers,
            json={"media_id": vid_id},
        )
        assert comp_v.status_code == 200, comp_v.text
        vid_out = comp_v.json()["data"]
        assert vid_out["width"] == 640
        assert vid_out["height"] == 480
        assert 5.5 <= vid_out["duration_seconds"] <= 6.5

        # Metadata inspection endpoint
        meta_res = await client.get(f"/api/v1/media/{vid_id}/metadata", headers=headers)
        assert meta_res.status_code == 200, meta_res.text
        meta = meta_res.json()["data"]
        assert meta["width"] == 640
        assert meta["height"] == 480
        assert meta["has_audio"] is True
        assert meta["video_codec"] is not None

        # Extract Reel cover frame at 2.5s
        frame_res = await client.post(
            f"/api/v1/media/{vid_id}/extract-frame",
            headers=headers,
            json={"timestamp_seconds": 2.5},
        )
        assert frame_res.status_code == 201, frame_res.text
        cover_out = frame_res.json()["data"]
        assert cover_out["media_type"] == "image"
        assert cover_out["mime_type"] == "image/jpeg"
        assert cover_out["source_media_id"] == vid_id

        # Invalid trim (start >= end) rejected
        bad_trim = await client.post(
            f"/api/v1/media/{vid_id}/transform",
            headers=headers,
            json={
                "aspect_ratio": "9:16",
                "trim_start_seconds": 4.0,
                "trim_end_seconds": 2.0,
            },
        )
        assert bad_trim.status_code == 422

        # Trim + 9:16 crop preserving audio via real FFmpeg
        trim_res = await client.post(
            f"/api/v1/media/{vid_id}/transform",
            headers=headers,
            json={
                "target_platform": "instagram",
                "post_format": "reel",
                "aspect_ratio": "9:16",
                "crop_x": 0.0,
                "crop_y": 0.0,
                "crop_width": 1.0,
                "crop_height": 1.0,
                "trim_start_seconds": 1.0,
                "trim_end_seconds": 4.2,
                "preserve_audio": True,
            },
        )
        assert trim_res.status_code == 202, trim_res.text
        job_id = trim_res.json()["data"]["job_id"]

        poll_res = await client.get(f"/api/v1/media/processing/{job_id}", headers=headers)
        assert poll_res.status_code == 200
        job_done = poll_res.json()["data"]
        assert job_done["status"] == "ready"
        trimmed = job_done["processed_media"]
        assert trimmed is not None
        assert trimmed["source_media_id"] == vid_id
        assert trimmed["height"] > trimmed["width"]  # Portrait 9:16
        assert 2.6 <= trimmed["duration_seconds"] <= 3.8
        assert trimmed["has_audio"] is True
        # Original video remains untouched
        assert r2_store[vid_key] == mp4_bytes

        # Pending job cancellation & ownership check
        db = get_db_manager().get_async_db()
        cancel_job_id = ObjectId()
        await db[Collections.MEDIA_PROCESSING_JOBS].insert_one(
            {
                "_id": cancel_job_id,
                "user_id": to_object_id(user["user"]["id"]),
                "source_media_id": to_object_id(vid_id),
                "output_media_id": None,
                "status": "pending",
                "params": {},
                "error_message": None,
                "created_at": utc_now(),
                "updated_at": utc_now(),
            }
        )
        assert (
            await client.post(
                f"/api/v1/media/processing/{cancel_job_id}/cancel",
                headers=intruder["headers"],
            )
        ).status_code == 404
        cancel_ok = await client.post(
            f"/api/v1/media/processing/{cancel_job_id}/cancel",
            headers=headers,
        )
        assert cancel_ok.status_code == 200
        assert cancel_ok.json()["data"]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_instagram_validation_collaborators_ai_label_alt_text_reel_story_caps(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="ig_rules@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]
    ig_acct = await _seed_ig_account(
        user_id=uid,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="rules_ig",
        platform_account_id="17841455501",
    )
    # Remove manage_comments scope on a second account to test permission gating
    ig_no_cmt = await _seed_ig_account(
        user_id=uid,
        account_type=AccountType.INSTAGRAM_CREATOR,
        username="no_comment_ig",
        platform_account_id="17841455502",
    )
    db = get_db_manager().get_async_db()
    await db[Collections.SOCIAL_ACCOUNTS].update_one(
        {"_id": ObjectId(ig_no_cmt)},
        {
            "$set": {
                "scopes": ["instagram_basic", "instagram_content_publish"],
                "capabilities.can_manage_comments": False,
            }
        },
    )

    small_img = await _seed_media_doc(user_id=uid, width=280, height=280)
    ok_img = await _seed_media_doc(user_id=uid, width=1080, height=1080)
    short_vid = await _seed_media_doc(
        user_id=uid,
        media_type=MediaType.VIDEO,
        mime_type="video/mp4",
        filename="short.mp4",
        width=1080,
        height=1920,
        duration_seconds=2.0,
    )
    long_story_vid = await _seed_media_doc(
        user_id=uid,
        media_type=MediaType.VIDEO,
        mime_type="video/mp4",
        filename="long.mp4",
        width=1080,
        height=1920,
        duration_seconds=75.0,
    )

    # 1. Invalid collaborator handle or >3 collaborators rejected by schema
    too_many = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "description": "Collab limit",
            "media_ids": [ok_img],
            "target_account_ids": [ig_acct],
            "collaborators": ["a_one", "b_two", "c_three", "d_four"],
        },
    )
    assert too_many.status_code == 422

    # 2. Story with collaborators & >60s video fails /validate + Story preview disables location
    story_post = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "description": "Invalid story",
            "media_ids": [long_story_vid],
            "target_account_ids": [ig_acct],
            "post_format": "story",
            "collaborators": ["partner_handle"],
        },
    )
    assert story_post.status_code == 201
    story_id = story_post.json()["data"]["id"]
    val_story = (await client.post(f"/api/v1/posts/{story_id}/validate", headers=headers)).json()["data"]
    assert val_story["all_valid"] is False
    errs = " ".join(val_story["variants"][0]["errors"]).lower()
    assert "60" in errs or "collaborator" in errs

    previews_story = (
        await client.get(f"/api/v1/posts/{story_id}/previews", headers=headers)
    ).json()["data"]
    assert previews_story[0]["location_supported"] is False
    assert previews_story[0]["first_comment_supported"] is False

    # 3. Reel < 3s fails /validate; small width < 320px fails /validate
    reel_short = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "description": "Short reel",
            "media_ids": [short_vid],
            "target_account_ids": [ig_acct],
            "post_format": "reel",
        },
    )
    val_reel = (
        await client.post(f"/api/v1/posts/{reel_short.json()['data']['id']}/validate", headers=headers)
    ).json()["data"]
    assert val_reel["all_valid"] is False

    tiny_post = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "description": "Tiny width",
            "media_ids": [small_img],
            "target_account_ids": [ig_acct],
            "post_format": "post",
        },
    )
    val_tiny = (
        await client.post(f"/api/v1/posts/{tiny_post.json()['data']['id']}/validate", headers=headers)
    ).json()["data"]
    assert val_tiny["all_valid"] is False

    # 4. Account lacking instagram_manage_comments cannot enable disable_comments
    no_cmt_post = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "description": "Comments off check",
            "media_ids": [ok_img],
            "target_account_ids": [ig_no_cmt],
            "post_format": "post",
            "disable_comments": True,
        },
    )
    val_nocmt = (
        await client.post(f"/api/v1/posts/{no_cmt_post.json()['data']['id']}/validate", headers=headers)
    ).json()["data"]
    assert val_nocmt["all_valid"] is False
    assert "instagram_manage_comments" in " ".join(val_nocmt["variants"][0]["errors"])


@pytest.mark.asyncio
async def test_instagram_adapter_payloads_ai_label_collaborators_alt_disable_comments_and_cover() -> None:
    adapter = InstagramAdapter()
    recorded_posts: list[tuple[str, dict[str, Any]]] = []

    def _mock_post(self: Any, url: str, **kwargs: Any) -> MagicMock:
        data = dict(kwargs.get("data") or kwargs.get("params") or kwargs.get("json") or {})
        recorded_posts.append((url, data))
        if url.endswith("/media"):
            return _mock_httpx_resp(200, {"id": f"cont_{len(recorded_posts)}"})
        if url.endswith("/media_publish"):
            return _mock_httpx_resp(200, {"id": "ig_live_media_1"})
        if url.endswith("/comments"):
            return _mock_httpx_resp(200, {"id": "ig_cmt_1"})
        if url.endswith("/ig_live_media_1") and "comment_enabled" in data:
            return _mock_httpx_resp(200, {"success": True})
        return _mock_httpx_resp(200, {"id": "ok"})

    def _mock_get(self: Any, url: str, **kwargs: Any) -> MagicMock:
        return _mock_httpx_resp(
            200,
            {"status_code": "FINISHED", "permalink": "https://www.instagram.com/p/CAROUSEL/"},
        )

    with (
        patch("httpx.Client.post", new=_mock_post),
        patch("httpx.Client.get", new=_mock_get),
    ):
        outcome = adapter.publish_post_sync(
            access_token="ig_tok_carousel",
            account={"platform_account_id": "17841400999", "username": "brand_acct"},
            snapshot={
                "caption": "Carousel launch",
                "post_format": "post",
                "collaborators": ["ally_one", "ally.two"],
                "is_ai_generated": True,
                "disable_comments": True,
                "first_comment": "Auto comment",
                "media_alt_texts": {"m1": "First slide alt", "m2": "Second slide alt"},
            },
            uploaded_media=[
                {"id": "m1", "media_type": "image", "download_url": "https://cdn.example.com/1.jpg"},
                {"id": "m2", "media_type": "image", "download_url": "https://cdn.example.com/2.jpg"},
            ],
        )

    assert outcome.success is True
    assert outcome.extra.get("comment_control_status") == "applied"
    assert outcome.extra.get("first_comment_status") == "published"
    child_1 = recorded_posts[0][1]
    child_2 = recorded_posts[1][1]
    assert child_1.get("alt_text") == "First slide alt"
    assert child_2.get("alt_text") == "Second slide alt"
    parent_container = recorded_posts[2][1]
    assert parent_container.get("is_ai_generated") == "true"
    assert "ally_one" in str(parent_container.get("collaborators"))
    assert recorded_posts[-1][1].get("comment_enabled") == "false"

    # Now test comment_enabled partial failure leaves post published + records failed status
    recorded_reel: list[tuple[str, dict[str, Any]]] = []

    def _mock_post_reel_partial(self: Any, url: str, **kwargs: Any) -> MagicMock:
        data = dict(kwargs.get("data") or kwargs.get("params") or kwargs.get("json") or {})
        recorded_reel.append((url, data))
        if url.endswith("/media"):
            return _mock_httpx_resp(200, {"id": "reel_cont_1"})
        if url.endswith("/media_publish"):
            return _mock_httpx_resp(200, {"id": "ig_reel_live_1"})
        if url.endswith("/ig_reel_live_1"):
            return _mock_httpx_resp(400, {"error": {"message": "Comments control rejected", "code": 10}})
        return _mock_httpx_resp(200, {"id": "ok"})

    with (
        patch("httpx.Client.post", new=_mock_post_reel_partial),
        patch("httpx.Client.get", new=_mock_get),
    ):
        reel_outcome = adapter.publish_post_sync(
            access_token="ig_tok_reel",
            account={"platform_account_id": "17841400999", "username": "brand_acct"},
            snapshot={
                "caption": "Reel launch",
                "post_format": "reel",
                "share_to_feed": False,
                "is_ai_generated": True,
                "disable_comments": True,
                "cover_url": "https://cdn.example.com/custom-cover.jpg",
                "thumb_offset_ms": 2500,
            },
            uploaded_media=[
                {"id": "v1", "media_type": "video", "download_url": "https://cdn.example.com/reel.mp4"},
            ],
        )

    assert reel_outcome.success is True
    assert reel_outcome.extra.get("comment_control_status") == "failed"
    assert recorded_reel[0][1].get("cover_url") == "https://cdn.example.com/custom-cover.jpg"
    assert recorded_reel[0][1].get("share_to_feed") == "false"


@pytest.mark.asyncio
async def test_instagram_locations_search_endpoint_results_and_permission_fallback(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="ig_loc@example.com")
    uid = user["user"]["id"]
    ig_acct = await _seed_ig_account(
        user_id=uid,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="loc_ig",
        platform_account_id="17841488801",
    )

    orig_get = httpx.AsyncClient.get

    async def _mock_places_ok(self: Any, url: str, **kwargs: Any) -> Any:
        if "graph.facebook.com" not in str(url):
            return await orig_get(self, url, **kwargs)
        assert "pages/search" in str(url)
        return _mock_httpx_resp(
            200,
            {
                "data": [
                    {
                        "id": "106377432729842",
                        "name": "Bengaluru",
                        "location": {"city": "Bengaluru", "country": "India"},
                    }
                ]
            },
        )

    with patch("httpx.AsyncClient.get", new=_mock_places_ok):
        res_ok = await client.get(
            f"/api/v1/integrations/instagram/locations/search?q=Bengaluru&account_id={ig_acct}",
            headers=user["headers"],
        )
    assert res_ok.status_code == 200, res_ok.text
    payload_ok = res_ok.json()["data"]
    assert payload_ok["supported"] is True
    assert payload_ok["items"][0]["id"] == "106377432729842"

    async def _mock_places_denied(self: Any, url: str, **kwargs: Any) -> Any:
        if "graph.facebook.com" not in str(url):
            return await orig_get(self, url, **kwargs)
        return _mock_httpx_resp(
            400,
            {
                "error": {
                    "message": "(#10) This endpoint requires the 'pages_read_engagement' permission.",
                    "code": 10,
                }
            },
        )

    with patch("httpx.AsyncClient.get", new=_mock_places_denied):
        res_fallback = await client.get(
            f"/api/v1/integrations/instagram/locations/search?q=Bengaluru&account_id={ig_acct}",
            headers=user["headers"],
        )
    assert res_fallback.status_code == 200, res_fallback.text
    payload_fb = res_fallback.json()["data"]
    assert payload_fb["supported"] is False
    assert payload_fb["items"] == []
    assert payload_fb["reason"]


@pytest.mark.asyncio
async def test_instagram_draft_persistence_clear_fields_and_schedule_validation(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="ig_draft@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]
    ig_acct = await _seed_ig_account(
        user_id=uid,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="draft_ig",
        platform_account_id="17841477701",
    )
    vid_id = await _seed_media_doc(
        user_id=uid,
        media_type=MediaType.VIDEO,
        mime_type="video/mp4",
        filename="reel.mp4",
        width=1080,
        height=1920,
        duration_seconds=12.0,
    )
    short_vid_id = await _seed_media_doc(
        user_id=uid,
        media_type=MediaType.VIDEO,
        mime_type="video/mp4",
        filename="too-short.mp4",
        width=1080,
        height=1920,
        duration_seconds=1.2,
    )
    cover_id = await _seed_media_doc(user_id=uid, width=1080, height=1920, filename="cover.jpg")

    created = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "title": "Reel Draft",
            "description": "Draft restore test",
            "media_ids": [vid_id],
            "target_account_ids": [ig_acct],
            "post_format": "reel",
            "collaborators": ["co_creator"],
            "is_ai_generated": True,
            "disable_comments": True,
            "thumb_offset_ms": 3000,
            "cover_media_id": cover_id,
            "location": "Mumbai",
            "location_id": "106377432729842",
            "first_comment": "Drop thoughts below",
            "media_alt_texts": {vid_id: "Product walkthrough clip"},
        },
    )
    assert created.status_code == 201, created.text
    draft = created.json()["data"]
    post_id = draft["id"]

    fetched = (await client.get(f"/api/v1/posts/{post_id}", headers=headers)).json()["data"]
    assert fetched["collaborators"] == ["co_creator"]
    assert fetched["is_ai_generated"] is True
    assert fetched["disable_comments"] is True
    assert fetched["thumb_offset_ms"] == 3000
    assert fetched["cover_media_id"] == cover_id
    assert fetched["first_comment"] == "Drop thoughts below"

    # Explicitly clear optional fields via PATCH -> model_fields_set clears them
    patched = await client.patch(
        f"/api/v1/posts/{post_id}",
        headers=headers,
        json={
            "version": fetched["version"],
            "location": None,
            "location_id": None,
            "first_comment": None,
            "cover_media_id": None,
            "collaborators": [],
            "disable_comments": False,
        },
    )
    assert patched.status_code == 200, patched.text
    updated = patched.json()["data"]
    assert updated["location"] is None
    assert updated["location_id"] is None
    assert updated["first_comment"] is None
    assert updated["cover_media_id"] is None
    assert updated["collaborators"] == []
    assert updated["disable_comments"] is False

    # Scheduling an invalid short Reel (<3s) fails validation rather than silently scheduling
    bad_reel = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "title": "Bad Reel",
            "description": "Too short",
            "media_ids": [short_vid_id],
            "target_account_ids": [ig_acct],
            "post_format": "reel",
        },
    )
    bad_id = bad_reel.json()["data"]["id"]
    bad_ver = bad_reel.json()["data"]["version"]
    future_iso = (utc_now() + timedelta(hours=2)).isoformat()
    sched_fail = await client.post(
        f"/api/v1/posts/{bad_id}/schedule",
        headers=headers,
        json={
            "scheduled_at": future_iso,
            "timezone": "Asia/Kolkata",
            "expected_version": bad_ver,
            "confirm_schedule": True,
        },
    )
    assert sched_fail.status_code in (400, 422), sched_fail.text



