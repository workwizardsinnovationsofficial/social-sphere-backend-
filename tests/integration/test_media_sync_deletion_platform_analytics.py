"""Integration tests covering media quality preservation, disconnected history preservation,
external deletion sync, per-destination deletion, YouTube Analytics v2, Facebook Graph v22+ insights,
metric availability separation, and non-zero coercion across platforms.
"""

import hashlib
import hmac
import io
import json
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from app.core.config import get_settings
from app.core.database import Collections, get_db_manager, to_object_id
from app.core.encryption import TokenEncryptor
from app.enums.media import MediaType
from app.enums.post import AnalyticsSyncStatus, PostStatus, PublicationStatus, PublishJobStatus
from app.enums.social import AccountType, ConnectionStatus, SocialPlatform
from app.services.analytics_service import DISCONNECTED_NOTICE
from app.services.media_processing import process_image_transform_sync, process_initial_image_bytes
from app.services.publish_service import build_snapshot_for_variant
from app.utils.time import utc_now
from app.workers.scheduled_tasks import sync_publication_existence_statuses
from bson import ObjectId
from httpx import AsyncClient
from PIL import Image

_ORIG_ASYNC_GET = httpx.AsyncClient.get


def _mock_resp(status_code: int, payload: dict[str, Any] | None = None, text: str = "") -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    if payload is not None:
        encoded = json.dumps(payload).encode("utf-8")
        resp.content = encoded
        resp.text = encoded.decode("utf-8")
        resp.json.return_value = payload
    else:
        resp.content = text.encode("utf-8")
        resp.text = text
        resp.json.return_value = {}
    resp.headers = httpx.Headers({})
    return resp


async def _register_verified_user(client: AsyncClient, email: str) -> tuple[str, dict[str, str]]:
    res = await client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "StrongPassword123!", "name": "QA Tester"},
    )
    assert res.status_code in (200, 201), res.text
    uid = res.json()["data"]["user"]["id"]
    db = get_db_manager().get_async_db()
    await db[Collections.USERS].update_one(
        {"_id": to_object_id(uid)},
        {"$set": {"is_verified": True}},
    )
    login = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "StrongPassword123!"},
    )
    assert login.status_code == 200, login.text
    token = login.json()["data"]["access_token"]
    return uid, {"Authorization": f"Bearer {token}"}


async def _seed_account(
    *,
    user_id: str,
    platform: SocialPlatform,
    account_type: AccountType,
    platform_account_id: str,
    username: str,
    display_name: str,
    access_token: str,
    scopes: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
    status: ConnectionStatus = ConnectionStatus.CONNECTED,
) -> str:
    db = get_db_manager().get_async_db()
    now = utc_now()
    uid = to_object_id(user_id)
    acct_res = await db[Collections.SOCIAL_ACCOUNTS].insert_one(
        {
            "user_id": uid,
            "platform": platform.value,
            "account_type": account_type.value,
            "platform_account_id": platform_account_id,
            "username": username,
            "display_name": display_name,
            "status": status.value,
            "scopes": scopes or [],
            "token_expires_at": now + timedelta(days=30),
            "metadata": metadata or {},
            "created_at": now,
            "updated_at": now,
        }
    )
    encryptor = TokenEncryptor(get_settings())
    await db[Collections.OAUTH_CONNECTIONS].insert_one(
        {
            "user_id": uid,
            "social_account_id": acct_res.inserted_id,
            "platform": platform.value,
            "access_token_encrypted": encryptor.encrypt(access_token),
            "refresh_token_encrypted": None,
            "token_type": "Bearer",
            "scopes": scopes or [],
            "token_expires_at": now + timedelta(days=30),
            "revoked_at": now if status == ConnectionStatus.DISCONNECTED else None,
            "created_at": now,
            "updated_at": now,
        }
    )
    return str(acct_res.inserted_id)


async def _seed_published_job(
    *,
    user_id: str,
    account_id: str,
    platform: SocialPlatform,
    account_type: AccountType,
    username: str,
    display_name: str,
    external_post_id: str,
    external_post_url: str,
    post_id: ObjectId | None = None,
    post_format: str = "post",
    content_type: str | None = None,
    caption: str = "Quality test post",
    media_objects: list[dict[str, Any]] | None = None,
    completed_at_offset_hours: float = 72.0,
) -> tuple[str, str]:
    db = get_db_manager().get_async_db()
    now = utc_now()
    completed_at = now - timedelta(hours=completed_at_offset_hours)
    uid = to_object_id(user_id)
    acct_oid = to_object_id(account_id)
    pid = post_id or ObjectId()
    if post_id is None:
        await db[Collections.POSTS].insert_one(
            {
                "_id": pid,
                "user_id": uid,
                "title": "Test",
                "description": caption,
                "status": PostStatus.PUBLISHED.value,
                "version": 1,
                "created_at": completed_at,
                "updated_at": completed_at,
            }
        )
    vid = ObjectId()
    await db[Collections.POST_VARIANTS].insert_one(
        {
            "_id": vid,
            "user_id": uid,
            "post_id": pid,
            "social_account_id": acct_oid,
            "platform": platform.value,
            "account_type": account_type.value,
            "caption": caption,
            "post_format": post_format,
            "content_type": content_type,
            "media_ids": [],
            "enabled": True,
            "created_at": completed_at,
            "updated_at": completed_at,
        }
    )
    job_id = ObjectId()
    await db[Collections.PUBLISH_JOBS].insert_one(
        {
            "_id": job_id,
            "user_id": uid,
            "post_id": pid,
            "variant_id": vid,
            "social_account_id": acct_oid,
            "platform": platform.value,
            "account_username": username,
            "account_display_name": display_name,
            "post_format": post_format,
            "content_type": content_type,
            "operation_id": f"op-{job_id}",
            "idempotency_key": f"idem-{job_id}",
            "snapshot": {
                "variant_id": str(vid),
                "platform": platform.value,
                "account_type": account_type.value,
                "platform_account_id": str(acct_oid),
                "username": username,
                "display_name": display_name,
                "caption": caption,
                "post_format": post_format,
                "content_type": content_type,
                "media_objects": media_objects or [],
            },
            "status": PublishJobStatus.PUBLISHED.value,
            "publication_status": PublicationStatus.PUBLISHED.value,
            "analytics_sync_status": AnalyticsSyncStatus.NEVER_SYNCED.value,
            "external_post_id": external_post_id,
            "external_post_url": external_post_url,
            "attempt_count": 1,
            "completed_at": completed_at,
            "created_at": completed_at,
            "updated_at": completed_at,
        }
    )
    return str(job_id), str(pid)


def test_media_quality_preserves_high_res_png_and_selects_variant_per_platform() -> None:
    """High-res PNG keeps full resolution & chooses lossless original for FB/LI/X while giving IG JPEG."""
    img = Image.new("RGBA", (3200, 1800), (20, 110, 220, 255))
    raw_buf = io.BytesIO()
    img.save(raw_buf, format="PNG")
    raw_png = raw_buf.getvalue()

    w, h, thumb_bytes, deriv_bytes = process_initial_image_bytes(
        raw_png, generate_jpeg_derivative=True
    )
    assert (w, h) == (3200, 1800)
    assert deriv_bytes is not None

    with Image.open(io.BytesIO(thumb_bytes)) as thumb_img:
        assert max(thumb_img.size) <= 512

    # IG JPEG derivative must NOT downscale 3200px down to 1440px
    with Image.open(io.BytesIO(deriv_bytes)) as deriv_img:
        assert deriv_img.size == (3200, 1800)

    # Image transform without narrow max_width preserves crisp 16:9 pixels
    out_w, out_h, _, _ = process_image_transform_sync(
        raw_png, aspect_ratio="16:9", output_format="PNG"
    )
    assert (out_w, out_h) == (3200, 1800)

    media_doc = {
        "_id": ObjectId(),
        "object_key": "users/u1/media/highres.png",
        "processed_key": "users/u1/processed/highres.jpg",
        "thumbnail_key": "users/u1/thumbnails/highres.jpg",
        "media_type": MediaType.IMAGE.value,
        "mime_type": "image/png",
        "file_size_bytes": len(raw_png),
        "processed_size_bytes": len(deriv_bytes),
        "width": 3200,
        "height": 1800,
        "duration_seconds": None,
        "filename": "highres.png",
    }

    ig_snap = build_snapshot_for_variant(
        variant={"_id": ObjectId(), "platform": "instagram", "account_type": "instagram_business"},
        account={"platform_account_id": "ig_1", "username": "ig_brand"},
        media_items=[media_doc],
    )
    fb_snap = build_snapshot_for_variant(
        variant={"_id": ObjectId(), "platform": "facebook", "account_type": "facebook_page"},
        account={"platform_account_id": "fb_1", "username": "fb_brand"},
        media_items=[media_doc],
    )
    li_snap = build_snapshot_for_variant(
        variant={"_id": ObjectId(), "platform": "linkedin", "account_type": "linkedin_organization"},
        account={"platform_account_id": "urn:li:organization:1", "username": "li_brand"},
        media_items=[media_doc],
    )

    assert ig_snap["media_objects"][0]["object_key"] == "users/u1/processed/highres.jpg"
    assert ig_snap["media_objects"][0]["variant_kind"] == "platform_jpeg_derivative"
    assert ig_snap["media_objects"][0]["original_object_key"] == "users/u1/media/highres.png"

    for snap in (fb_snap, li_snap):
        assert snap["media_objects"][0]["object_key"] == "users/u1/media/highres.png"
        assert snap["media_objects"][0]["mime_type"] == "image/png"
        assert snap["media_objects"][0]["variant_kind"] == "original"
        assert snap["media_objects"][0]["thumbnail_key"] == "users/u1/thumbnails/highres.jpg"


@pytest.mark.asyncio
async def test_facebook_post_and_reel_insights_v22_and_permissions(test_app: Any) -> None:
    """Facebook insights use v22+ post_media_view & video_insights without coercing missing values to zero."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://testserver"
    ) as client:
        uid, headers = await _register_verified_user(client, "fb_insights@example.com")
        fb_acct = await _seed_account(
            user_id=uid,
            platform=SocialPlatform.FACEBOOK,
            account_type=AccountType.FACEBOOK_PAGE,
            platform_account_id="100200300",
            username="fbpage",
            display_name="SocialSphere FB",
            access_token="fb_page_tok",
            scopes=["pages_show_list", "pages_read_engagement", "pages_manage_posts", "read_insights"],
            metadata={"tasks": ["MANAGE", "CREATE_CONTENT", "ANALYZE"]},
        )

        post_pub_id, _ = await _seed_published_job(
            user_id=uid,
            account_id=fb_acct,
            platform=SocialPlatform.FACEBOOK,
            account_type=AccountType.FACEBOOK_PAGE,
            username="fbpage",
            display_name="SocialSphere FB",
            external_post_id="100200300_999111",
            external_post_url="https://www.facebook.com/100200300_999111",
            post_format="post",
            content_type="photo",
        )
        reel_pub_id, _ = await _seed_published_job(
            user_id=uid,
            account_id=fb_acct,
            platform=SocialPlatform.FACEBOOK,
            account_type=AccountType.FACEBOOK_PAGE,
            username="fbpage",
            display_name="SocialSphere FB",
            external_post_id="777888999",
            external_post_url="https://www.facebook.com/reel/777888999",
            post_format="reel",
            content_type="reel",
        )

        async def _mock_fb_get(self: Any, url: str, **kwargs: Any) -> Any:
            if not str(url).startswith("https://graph.facebook.com"):
                return await _ORIG_ASYNC_GET(self, url, **kwargs)
            params = kwargs.get("params") or {}
            metric = str(params.get("metric") or "")
            if url.endswith("/100200300_999111"):
                return _mock_resp(
                    200,
                    {
                        "id": "100200300_999111",
                        "permalink_url": "https://www.facebook.com/100200300_999111",
                        "reactions": {"summary": {"total_count": 42}},
                        "comments": {"summary": {"total_count": 0}},
                        "shares": {"count": 7},
                    },
                )
            if url.endswith("/100200300_999111/insights"):
                if "post_media_view" in metric:
                    return _mock_resp(
                        200,
                        {
                            "data": [
                                {"name": "post_media_view", "values": [{"value": 1850}]},
                                {"name": "post_total_media_view_unique", "values": [{"value": 1240}]},
                            ]
                        },
                    )
                if metric == "post_clicks":
                    return _mock_resp(200, {"data": [{"name": "post_clicks", "values": [{"value": 63}]}]})
                if metric == "post_reactions_by_type_total":
                    return _mock_resp(
                        200,
                        {"data": [{"name": "post_reactions_by_type_total", "values": [{"value": {"like": 30, "love": 12}}]}]},
                    )
                return _mock_resp(400, {"error": {"code": 100, "message": "Invalid metric"}})

            if url.endswith("/777888999"):
                return _mock_resp(
                    200,
                    {
                        "id": "777888999",
                        "permalink_url": "https://www.facebook.com/reel/777888999",
                        "likes": {"summary": {"total_count": 90}},
                        "comments": {"summary": {"total_count": 12}},
                    },
                )
            if url.endswith("/777888999/video_insights"):
                if "blue_reels_play_count" in metric:
                    return _mock_resp(
                        200,
                        {
                            "data": [
                                {"name": "blue_reels_play_count", "values": [{"value": 5400}]},
                                {"name": "fb_reels_replay_count", "values": [{"value": 320}]},
                            ]
                        },
                    )
                if metric == "total_video_impressions_unique":
                    return _mock_resp(200, {"data": [{"name": "total_video_impressions_unique", "values": [{"value": 4100}]}]})
                if metric == "post_video_avg_time_watched":
                    return _mock_resp(200, {"data": [{"name": "post_video_avg_time_watched", "values": [{"value": 9500}]}]})
                if metric == "post_video_view_time":
                    return _mock_resp(200, {"data": [{"name": "post_video_view_time", "values": [{"value": 480000}]}]})
                return _mock_resp(400, {"error": {"code": 100, "message": "Not exposed on reel"}})
            return _mock_resp(404, {})

        with patch("httpx.AsyncClient.get", new=_mock_fb_get):
            post_res = await client.get(f"/api/v1/history/{post_pub_id}/insights", headers=headers)
            assert post_res.status_code == 200, post_res.text
            p_data = post_res.json()["data"]
            assert p_data["platform"] == "facebook"
            assert p_data["overview"]["views"] == 1850
            assert p_data["overview"]["accounts_reached"] == 1240
            assert p_data["overview"]["clicks"] == 63
            assert p_data["engagement"]["likes"] == 42
            assert p_data["engagement"]["comments"] == 0
            assert p_data["engagement"]["shares"] == 7
            assert p_data["engagement"]["saves"] is None
            assert p_data["reactions_breakdown"] == {"like": 30, "love": 12}
            assert p_data["metric_availability"]["saves"]["status"] == "unsupported"
            assert p_data["metric_availability"]["profile_visits"]["status"] == "unsupported"

            reel_res = await client.get(f"/api/v1/history/{reel_pub_id}/insights", headers=headers)
            assert reel_res.status_code == 200, reel_res.text
            r_data = reel_res.json()["data"]
            assert r_data["content_type"] == "reel"
            assert r_data["overview"]["views"] == 5400
            assert r_data["overview"]["accounts_reached"] == 4100
            assert r_data["reel_performance"]["avg_watch_time_ms"] == 9500
            assert r_data["reel_performance"]["replays"] == 320
            # Reel has no shares field -> shares must stay null (not coerced to 0) and mark partial total
            assert r_data["engagement"]["shares"] is None
            assert r_data["overview"]["interactions_is_calculated"] is True


@pytest.mark.asyncio
async def test_youtube_video_and_shorts_analytics_and_missing_scope(test_app: Any) -> None:
    """YouTube fetches Data API v3 + Analytics API v2, handles Shorts, and keeps Data API on 403."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://testserver"
    ) as client:
        uid, headers = await _register_verified_user(client, "yt_analytics@example.com")
        yt_acct = await _seed_account(
            user_id=uid,
            platform=SocialPlatform.YOUTUBE,
            account_type=AccountType.YOUTUBE_CHANNEL,
            platform_account_id="UC_CHANNEL_1",
            username="@ytcreator",
            display_name="YT Creator",
            access_token="yt_tok_1",
            scopes=[
                "https://www.googleapis.com/auth/youtube.upload",
                "https://www.googleapis.com/auth/youtube.readonly",
                "https://www.googleapis.com/auth/yt-analytics.readonly",
            ],
        )
        yt_vid_id, _ = await _seed_published_job(
            user_id=uid,
            account_id=yt_acct,
            platform=SocialPlatform.YOUTUBE,
            account_type=AccountType.YOUTUBE_CHANNEL,
            username="@ytcreator",
            display_name="YT Creator",
            external_post_id="vid_abc123",
            external_post_url="https://www.youtube.com/shorts/vid_abc123",
            post_format="shorts",
            content_type="shorts",
        )

        async def _mock_yt_get(self: Any, url: str, **kwargs: Any) -> Any:
            if not str(url).startswith("https://"):
                return await _ORIG_ASYNC_GET(self, url, **kwargs)
            params = kwargs.get("params") or {}
            if "googleapis.com/youtube/v3/videos" in url:
                return _mock_resp(
                    200,
                    {
                        "items": [
                            {
                                "id": "vid_abc123",
                                "snippet": {
                                    "channelId": "UC_CHANNEL_1",
                                    "publishedAt": "2026-12-01T10:00:00Z",
                                    "description": "Test #shorts",
                                },
                                "contentDetails": {"duration": "PT38S"},
                                "statistics": {"viewCount": "12400", "likeCount": "620", "commentCount": "0"},
                            }
                        ]
                    },
                )
            if "youtubeanalytics.googleapis.com/v2/reports" in url:
                dims = str(params.get("dimensions") or "")
                if not dims:
                    return _mock_resp(
                        200,
                        {
                            "columnHeaders": [
                                {"name": "views"},
                                {"name": "likes"},
                                {"name": "comments"},
                                {"name": "shares"},
                                {"name": "estimatedMinutesWatched"},
                                {"name": "averageViewDuration"},
                                {"name": "averageViewPercentage"},
                                {"name": "subscribersGained"},
                                {"name": "subscribersLost"},
                            ],
                            "rows": [[12400, 620, 0, 55, 7850.5, 38.0, 100.0, 48, 3]],
                        },
                    )
                if dims == "day":
                    return _mock_resp(
                        200,
                        {
                            "columnHeaders": [
                                {"name": "day"},
                                {"name": "views"},
                                {"name": "likes"},
                                {"name": "comments"},
                                {"name": "shares"},
                                {"name": "estimatedMinutesWatched"},
                                {"name": "averageViewDuration"},
                                {"name": "subscribersGained"},
                                {"name": "subscribersLost"},
                            ],
                            "rows": [
                                ["2026-12-01", 4000, 210, 0, 18, 2500, 37.5, 15, 1],
                                ["2026-12-02", 8400, 410, 0, 37, 5350.5, 38.2, 33, 2],
                            ],
                        },
                    )
                if dims == "insightTrafficSourceType":
                    return _mock_resp(
                        200,
                        {"rows": [["SHORTS", 9800, 6000], ["YT_SEARCH", 2600, 1850.5]]},
                    )
                if dims == "ageGroup,gender":
                    return _mock_resp(
                        200,
                        {"rows": [["age18-24", "MALE", 42.5], ["age25-34", "FEMALE", 57.5]]},
                    )
            return _mock_resp(404, {})

        with patch("httpx.AsyncClient.get", new=_mock_yt_get):
            res = await client.get(f"/api/v1/history/{yt_vid_id}/insights", headers=headers)
            assert res.status_code == 200, res.text
            data = res.json()["data"]
            assert data["platform"] == "youtube"
            assert data["is_shorts"] is True
            ytm = data["youtube_metrics"]
            assert ytm["views"] == 12400
            assert ytm["likes"] == 620
            assert ytm["comments"] == 0  # Genuine numeric 0 preserved
            assert ytm["shares"] == 55
            assert ytm["estimated_minutes_watched"] == 7850.5
            assert ytm["average_view_duration_seconds"] == 38.0
            assert ytm["average_view_percentage"] == 100.0
            assert ytm["subscribers_gained"] == 48
            assert ytm["subscribers_lost"] == 3
            assert ytm["net_subscribers"] == 45
            assert data["engagement"]["saves"] is None
            assert data["metric_availability"]["saves"]["status"] == "unsupported"
            assert data["metric_availability"]["profile_visits"]["status"] == "unsupported"
            assert data["views_breakdown"]["top_sources"][0]["label"] == "Shorts Feed"
            assert len(data["audience_demographics"]["age"]) == 2

            trends = await client.get(f"/api/v1/history/{yt_vid_id}/insights/trends", headers=headers)
            assert trends.status_code == 200, trends.text
            t_data = trends.json()["data"]
            assert t_data["metric_type"] == "provider_daily_reports"
            assert len(t_data["points"]) == 2


@pytest.mark.asyncio
async def test_disconnect_preserves_history_and_reconnect_resumes_without_duplicates(
    test_app: Any,
) -> None:
    """Disconnecting keeps all history, analytics, archived media & exact notice; reconnecting restores ID cleanly."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://testserver"
    ) as client:
        uid, headers = await _register_verified_user(client, "disc_reconnect@example.com")
        fb_acct = await _seed_account(
            user_id=uid,
            platform=SocialPlatform.FACEBOOK,
            account_type=AccountType.FACEBOOK_PAGE,
            platform_account_id="page_disc_1",
            username="discpage",
            display_name="Preserved Page",
            access_token="tok_before",
        )
        pub_id, _ = await _seed_published_job(
            user_id=uid,
            account_id=fb_acct,
            platform=SocialPlatform.FACEBOOK,
            account_type=AccountType.FACEBOOK_PAGE,
            username="discpage",
            display_name="Preserved Page",
            external_post_id="page_disc_1_111",
            external_post_url="https://www.facebook.com/page_disc_1_111",
            caption="Must survive disconnect!",
        )
        db = get_db_manager().get_async_db()
        now = utc_now()
        await db[Collections.ANALYTICS].insert_one(
            {
                "user_id": to_object_id(uid),
                "social_account_id": to_object_id(fb_acct),
                "platform": "facebook",
                "publication_id": to_object_id(pub_id),
                "external_post_id": "page_disc_1_111",
                "views": 950,
                "likes": 45,
                "comments": 6,
                "shares": 3,
                "supported": True,
                "data_freshness": "fresh",
                "synced_at": now - timedelta(hours=2),
                "created_at": now - timedelta(hours=2),
                "updated_at": now - timedelta(hours=2),
            }
        )

        # Disconnect the account
        disc_resp = await client.delete(f"/api/v1/connections/{fb_acct}", headers=headers)
        assert disc_resp.status_code == 200, disc_resp.text

        # History still contains publication + analytics + exact disconnected message
        hist_resp = await client.get("/api/v1/history", headers=headers)
        assert hist_resp.status_code == 200
        items = hist_resp.json()["data"]["items"]
        assert len(items) == 1
        assert items[0]["account_disconnected"] is True
        assert items[0]["disconnected_message"] == DISCONNECTED_NOTICE
        assert items[0]["publication_status"] == PublicationStatus.ACCOUNT_DISCONNECTED.value
        assert items[0]["analytics_preview"]["views"] == 950
        assert items[0]["caption"] == "Must survive disconnect!"

        # Refresh insights must NOT wipe cached metrics or throw away history
        ins_resp = await client.post(f"/api/v1/history/{pub_id}/insights/refresh", headers=headers)
        assert ins_resp.status_code == 200, ins_resp.text
        ins = ins_resp.json()["data"]
        assert ins["account_disconnected"] is True
        assert ins["disconnected_message"] == DISCONNECTED_NOTICE
        assert ins["overview"]["views"] == 950
        assert ins["engagement"]["likes"] == 45

        # Reconnect matching platform_account_id via OAuth upsert
        from app.core.redis import get_redis_manager
        from app.services.oauth_service import OAuthConnectionService

        oauth = OAuthConnectionService(db, get_redis_manager(), get_settings())
        reconnected = await oauth._upsert_connected_candidate(
            user_id=to_object_id(uid),
            provider=SocialPlatform.FACEBOOK,
            platform_account_id="page_disc_1",
            account_type=AccountType.FACEBOOK_PAGE,
            username="discpage",
            display_name="Preserved Page",
            profile_image_url=None,
            metadata={"tasks": ["ANALYZE", "CREATE_CONTENT"]},
            scopes=["pages_show_list", "pages_read_engagement", "read_insights"],
            access_token_encrypted=oauth.token_service.encrypt_token("tok_after"),
            token_type="Bearer",
            token_expires_at=None,
        )
        assert reconnected.id == fb_acct

        hist_after = await client.get("/api/v1/history", headers=headers)
        items_after = hist_after.json()["data"]["items"]
        assert len(items_after) == 1  # No duplicate history records
        assert items_after[0]["account_disconnected"] is False
        assert items_after[0]["publication_status"] == PublicationStatus.PUBLISHED.value


@pytest.mark.asyncio
async def test_external_deletion_sync_webhooks_and_transient_error_safety(test_app: Any) -> None:
    """Distinguish confirmed deletion (via sync & webhooks) from 401/403/5xx while preserving analytics."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://testserver"
    ) as client:
        uid, headers = await _register_verified_user(client, "ext_del@example.com")
        fb_acct = await _seed_account(
            user_id=uid,
            platform=SocialPlatform.FACEBOOK,
            account_type=AccountType.FACEBOOK_PAGE,
            platform_account_id="fb_del_page",
            username="fbdel",
            display_name="FB Del",
            access_token="fb_tok",
        )
        li_acct = await _seed_account(
            user_id=uid,
            platform=SocialPlatform.LINKEDIN,
            account_type=AccountType.LINKEDIN_ORGANIZATION,
            platform_account_id="urn:li:organization:555",
            username="lidel",
            display_name="LI Del",
            access_token="li_tok",
        )
        fb_pub_id, _ = await _seed_published_job(
            user_id=uid,
            account_id=fb_acct,
            platform=SocialPlatform.FACEBOOK,
            account_type=AccountType.FACEBOOK_PAGE,
            username="fbdel",
            display_name="FB Del",
            external_post_id="fb_del_page_222",
            external_post_url="https://www.facebook.com/fb_del_page_222",
        )
        li_pub_id, _ = await _seed_published_job(
            user_id=uid,
            account_id=li_acct,
            platform=SocialPlatform.LINKEDIN,
            account_type=AccountType.LINKEDIN_ORGANIZATION,
            username="lidel",
            display_name="LI Del",
            external_post_id="urn:li:share:999888",
            external_post_url="https://www.linkedin.com/feed/update/urn%3Ali%3Ashare%3A999888",
        )

        # 1. Transient 503 on LinkedIn status check must NOT mark as deleted
        def _li_transient_get(self: Any, url: str, **kwargs: Any) -> MagicMock:
            return _mock_resp(503, {"message": "Upstream down"})

        with patch("httpx.Client.get", new=_li_transient_get):
            sync_503 = await client.post(f"/api/v1/history/{li_pub_id}/sync-status", headers=headers)
            assert sync_503.status_code == 200
            assert sync_503.json()["data"]["publication_status"] == PublicationStatus.SYNCHRONIZATION_FAILED.value

        # 2. Confirmed 404 on LinkedIn via background sync marks DELETED_EXTERNALLY (clear cooldown timestamp first)
        db = get_db_manager().get_async_db()
        await db[Collections.PUBLISH_JOBS].update_one(
            {"_id": to_object_id(li_pub_id)},
            {"$set": {"publication_status_checked_at": None}},
        )

        def _li_deleted_get(self: Any, url: str, **kwargs: Any) -> MagicMock:
            if "linkedin.com/rest/posts/" in url:
                return _mock_resp(404, {"message": "Not found"})
            return _mock_resp(200, {"id": "fb_del_page_222", "permalink_url": "https://www.facebook.com/fb_del_page_222"})

        with patch("httpx.Client.get", new=_li_deleted_get):
            bg_res = sync_publication_existence_statuses()
            assert bg_res["deleted_detected"] >= 1

        li_detail = await client.get(f"/api/v1/history/{li_pub_id}", headers=headers)
        assert li_detail.json()["data"]["publication_status"] == PublicationStatus.DELETED_EXTERNALLY.value

        # 3. Facebook Page webhook detects external deletion cleanly
        settings = get_settings()
        body_dict = {
            "object": "page",
            "entry": [
                {
                    "id": "fb_del_page",
                    "changes": [
                        {
                            "field": "feed",
                            "value": {"item": "post", "verb": "remove", "post_id": "fb_del_page_222"},
                        }
                    ],
                }
            ],
        }
        raw_body = json.dumps(body_dict).encode("utf-8")
        sig = "sha256=" + hmac.new(settings.FACEBOOK_APP_SECRET.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        wh_res = await client.post(
            "/api/v1/webhooks/meta",
            content=raw_body,
            headers={"X-Hub-Signature-256": sig, "Content-Type": "application/json"},
        )
        assert wh_res.status_code == 200, wh_res.text
        assert wh_res.json()["data"]["external_deletions_detected"] == 1

        fb_detail = await client.get(f"/api/v1/history/{fb_pub_id}", headers=headers)
        assert fb_detail.json()["data"]["publication_status"] == PublicationStatus.DELETED_EXTERNALLY.value


@pytest.mark.asyncio
async def test_single_destination_delete_vs_local_history_removal_and_ig_unsupported(
    test_app: Any,
) -> None:
    """Deleting one destination never deletes sibling accounts; local removal leaves provider untouched; IG shows manual fallback."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://testserver"
    ) as client:
        uid, headers = await _register_verified_user(client, "del_flows@example.com")
        fb_acct = await _seed_account(
            user_id=uid,
            platform=SocialPlatform.FACEBOOK,
            account_type=AccountType.FACEBOOK_PAGE,
            platform_account_id="fb_page_a",
            username="fba",
            display_name="FB A",
            access_token="fb_tok",
        )
        x_acct = await _seed_account(
            user_id=uid,
            platform=SocialPlatform.X,
            account_type=AccountType.X_USER,
            platform_account_id="x_user_1",
            username="xuser",
            display_name="X User",
            access_token="x_tok",
        )
        ig_acct = await _seed_account(
            user_id=uid,
            platform=SocialPlatform.INSTAGRAM,
            account_type=AccountType.INSTAGRAM_BUSINESS,
            platform_account_id="ig_user_1",
            username="iguser",
            display_name="IG User",
            access_token="ig_tok",
        )

        shared_post = ObjectId()
        fb_pub, _ = await _seed_published_job(
            user_id=uid,
            account_id=fb_acct,
            platform=SocialPlatform.FACEBOOK,
            account_type=AccountType.FACEBOOK_PAGE,
            username="fba",
            display_name="FB A",
            external_post_id="fb_page_a_555",
            external_post_url="https://www.facebook.com/fb_page_a_555",
            post_id=shared_post,
        )
        x_pub, _ = await _seed_published_job(
            user_id=uid,
            account_id=x_acct,
            platform=SocialPlatform.X,
            account_type=AccountType.X_USER,
            username="xuser",
            display_name="X User",
            external_post_id="1999888777",
            external_post_url="https://x.com/xuser/status/1999888777",
            post_id=shared_post,
        )
        ig_pub, _ = await _seed_published_job(
            user_id=uid,
            account_id=ig_acct,
            platform=SocialPlatform.INSTAGRAM,
            account_type=AccountType.INSTAGRAM_BUSINESS,
            username="iguser",
            display_name="IG User",
            external_post_id="ig_media_999",
            external_post_url="https://www.instagram.com/p/XYZ/",
            post_id=shared_post,
        )

        # Confirmation required
        no_conf = await client.post(
            f"/api/v1/history/{fb_pub}/delete",
            headers=headers,
            json={"mode": "delete_from_social", "confirm": False},
        )
        assert no_conf.status_code == 422
        assert no_conf.json()["error"]["code"] == "CONFIRMATION_REQUIRED"

        # Delete FB from social media -> ONLY fb_pub deleted, x_pub stays Published
        deleted_urls: list[str] = []

        def _mock_delete(self: Any, url: str, **kwargs: Any) -> MagicMock:
            deleted_urls.append(url)
            return _mock_resp(200, {"success": True})

        with patch("httpx.Client.delete", new=_mock_delete):
            del_fb = await client.post(
                f"/api/v1/history/{fb_pub}/delete",
                headers=headers,
                json={"mode": "delete_from_social", "confirm": True},
            )
        assert del_fb.status_code == 200, del_fb.text
        assert del_fb.json()["data"]["deleted_from_provider"] is True
        assert del_fb.json()["data"]["publication_status"] == PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value
        assert len(deleted_urls) == 1 and "fb_page_a_555" in deleted_urls[0]

        x_detail = await client.get(f"/api/v1/history/{x_pub}", headers=headers)
        assert x_detail.json()["data"]["publication_status"] == PublicationStatus.PUBLISHED.value

        # Instagram delete_from_social gracefully reports API deletion unsupported & provides permalink
        del_ig = await client.post(
            f"/api/v1/history/{ig_pub}/delete",
            headers=headers,
            json={"mode": "delete_from_social", "confirm": True},
        )
        assert del_ig.status_code == 200
        assert del_ig.json()["data"]["supports_api_delete"] is False
        assert del_ig.json()["data"]["deleted_from_provider"] is False
        assert del_ig.json()["data"]["external_post_url"] == "https://www.instagram.com/p/XYZ/"

        # Remove X from local SocialSphere history ONLY -> zero provider DELETE calls, hidden from list
        deleted_urls.clear()
        with patch("httpx.Client.delete", new=_mock_delete):
            rem_x = await client.post(
                f"/api/v1/history/{x_pub}/delete",
                headers=headers,
                json={"mode": "remove_from_history", "confirm": True},
            )
        assert rem_x.status_code == 200
        assert rem_x.json()["data"]["removed_from_history"] is True
        assert rem_x.json()["data"]["deleted_from_provider"] is False
        assert deleted_urls == []

        hist_after = await client.get("/api/v1/history", headers=headers)
        ids_left = {i["id"] for i in hist_after.json()["data"]["items"]}
        assert x_pub not in ids_left
        assert fb_pub in ids_left and ig_pub in ids_left


@pytest.mark.asyncio
async def test_video_variant_and_partial_permissions_and_cached_preservation(test_app: Any) -> None:
    """Video snapshots preserve originals cleanly; YouTube 403 keeps Data API metrics; FB temporary failure preserves cache."""
    video_doc = {
        "_id": ObjectId(),
        "object_key": "users/u1/media/4k_master.mp4",
        "thumbnail_key": "users/u1/thumbnails/4k_master.jpg",
        "media_type": MediaType.VIDEO.value,
        "mime_type": "video/mp4",
        "file_size_bytes": 42_000_000,
        "width": 3840,
        "height": 2160,
        "duration_seconds": 65.0,
        "filename": "4k_master.mp4",
    }
    yt_snap = build_snapshot_for_variant(
        variant={"_id": ObjectId(), "platform": "youtube", "account_type": "youtube_channel"},
        account={"platform_account_id": "UC1", "username": "@yt1"},
        media_items=[video_doc],
    )
    assert yt_snap["media_objects"][0]["object_key"] == "users/u1/media/4k_master.mp4"
    assert yt_snap["media_objects"][0]["original_object_key"] == "users/u1/media/4k_master.mp4"
    assert yt_snap["media_objects"][0]["thumbnail_key"] == "users/u1/thumbnails/4k_master.jpg"
    assert yt_snap["media_objects"][0]["width"] == 3840

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://testserver"
    ) as client:
        uid, headers = await _register_verified_user(client, "perms_cache@example.com")
        yt_acct = await _seed_account(
            user_id=uid,
            platform=SocialPlatform.YOUTUBE,
            account_type=AccountType.YOUTUBE_CHANNEL,
            platform_account_id="UC_PARTIAL",
            username="@ytpart",
            display_name="YT Partial",
            access_token="yt_tok_p",
        )
        fb_acct = await _seed_account(
            user_id=uid,
            platform=SocialPlatform.FACEBOOK,
            account_type=AccountType.FACEBOOK_PAGE,
            platform_account_id="fb_cache_page",
            username="fbcache",
            display_name="FB Cache",
            access_token="fb_tok_c",
        )
        yt_pub, _ = await _seed_published_job(
            user_id=uid,
            account_id=yt_acct,
            platform=SocialPlatform.YOUTUBE,
            account_type=AccountType.YOUTUBE_CHANNEL,
            username="@ytpart",
            display_name="YT Partial",
            external_post_id="vid_partial_1",
            external_post_url="https://www.youtube.com/watch?v=vid_partial_1",
            post_format="video",
            content_type="video",
        )
        fb_pub, _ = await _seed_published_job(
            user_id=uid,
            account_id=fb_acct,
            platform=SocialPlatform.FACEBOOK,
            account_type=AccountType.FACEBOOK_PAGE,
            username="fbcache",
            display_name="FB Cache",
            external_post_id="fb_cache_page_777",
            external_post_url="https://www.facebook.com/fb_cache_page_777",
        )

        # YouTube Data API v3 succeeds while Analytics API v2 returns 403 permission missing
        async def _mock_yt_partial(self: Any, url: str, **kwargs: Any) -> Any:
            if not str(url).startswith("https://"):
                return await _ORIG_ASYNC_GET(self, url, **kwargs)
            if "googleapis.com/youtube/v3/videos" in url:
                return _mock_resp(
                    200,
                    {
                        "items": [
                            {
                                "id": "vid_partial_1",
                                "snippet": {"channelId": "UC_PARTIAL", "publishedAt": "2026-12-01T00:00:00Z"},
                                "contentDetails": {"duration": "PT4M10S"},
                                "statistics": {"viewCount": "500", "likeCount": "25", "commentCount": "3"},
                            }
                        ]
                    },
                )
            if "youtubeanalytics.googleapis.com/v2/reports" in url:
                return _mock_resp(403, {"error": {"code": 403, "message": "Forbidden"}})
            return _mock_resp(404, {})

        with patch("httpx.AsyncClient.get", new=_mock_yt_partial):
            res = await client.get(f"/api/v1/history/{yt_pub}/insights", headers=headers)
        assert res.status_code == 200
        yt_d = res.json()["data"]
        assert yt_d["overview"]["views"] == 500
        assert yt_d["engagement"]["likes"] == 25
        # Watch time & shares unavailable -> stay None (not 0), availability marks permission_required
        assert yt_d["youtube_metrics"]["estimated_minutes_watched"] is None
        assert yt_d["youtube_metrics"]["shares"] is None
        assert yt_d["metric_availability"]["estimated_minutes_watched"]["status"] == "permission_required"
        assert yt_d["metric_availability"]["shares"]["status"] == "permission_required"

        # Seed valid cached Facebook analytics, then simulate Graph API 503 temporary failure
        db = get_db_manager().get_async_db()
        now = utc_now()
        await db[Collections.ANALYTICS].insert_one(
            {
                "user_id": to_object_id(uid),
                "social_account_id": to_object_id(fb_acct),
                "platform": "facebook",
                "publication_id": to_object_id(fb_pub),
                "external_post_id": "fb_cache_page_777",
                "views": 2200,
                "reach": 1600,
                "likes": 88,
                "comments": 14,
                "shares": 9,
                "supported": True,
                "data_freshness": "fresh",
                "synced_at": now - timedelta(hours=1),
                "created_at": now - timedelta(hours=1),
                "updated_at": now - timedelta(hours=1),
            }
        )

        async def _mock_fb_503(self: Any, url: str, **kwargs: Any) -> Any:
            if not str(url).startswith("https://"):
                return await _ORIG_ASYNC_GET(self, url, **kwargs)
            return _mock_resp(503, {"error": {"code": 2, "message": "Service temporarily unavailable"}})

        with patch("httpx.AsyncClient.get", new=_mock_fb_503):
            fb_res = await client.post(f"/api/v1/history/{fb_pub}/insights/refresh", headers=headers)
        assert fb_res.status_code == 200
        fb_d = fb_res.json()["data"]
        assert fb_d["overview"]["views"] == 2200
        assert fb_d["overview"]["accounts_reached"] == 1600
        assert fb_d["engagement"]["likes"] == 88
        assert fb_d["data_freshness"] == "stale_cached"
        assert fb_d["analytics_sync_status"] == AnalyticsSyncStatus.STALE.value


@pytest.mark.asyncio
async def test_facebook_error12_reconciliation_story_and_video_status_delete(
    test_app: Any,
) -> None:
    """Reconciles bare FB photo IDs without Error #12, handles Stories cleanly, and forwards provider_ids to delete."""
    from app.core.redis import get_redis_manager
    from app.integrations.base import PublishOutcome
    from app.integrations.facebook.adapter import FacebookAdapter
    from app.workers.publish_tasks import _apply_terminal_or_processing_outcome

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://testserver"
    ) as client:
        uid, headers = await _register_verified_user(client, "fb_rec12@example.com")
        fb_acct = await _seed_account(
            user_id=uid,
            platform=SocialPlatform.FACEBOOK,
            account_type=AccountType.FACEBOOK_PAGE,
            platform_account_id="fb_page_r",
            username="fbpagereconcile",
            display_name="FB Reconcile",
            access_token="fb_rec_tok",
            scopes=[
                "pages_show_list",
                "pages_read_engagement",
                "pages_read_user_content",
                "pages_manage_posts",
                "pages_manage_engagement",
                "read_insights",
            ],
        )
        # Seed bare numeric photo ID where direct /{id} triggers Graph #12 singular statuses deprecation
        photo_pub, _ = await _seed_published_job(
            user_id=uid,
            account_id=fb_acct,
            platform=SocialPlatform.FACEBOOK,
            account_type=AccountType.FACEBOOK_PAGE,
            username="fbpagereconcile",
            display_name="FB Reconcile",
            external_post_id="900100001",
            external_post_url="https://www.facebook.com/900100001",
            post_format="post",
            media_objects=[{"media_type": "image", "original_url": "https://cdn.example.com/photo.jpg"}],
        )
        # Seed Facebook Story with explicit provider_ids
        story_pub, _ = await _seed_published_job(
            user_id=uid,
            account_id=fb_acct,
            platform=SocialPlatform.FACEBOOK,
            account_type=AccountType.FACEBOOK_PAGE,
            username="fbpagereconcile",
            display_name="FB Reconcile",
            external_post_id="story_7001",
            external_post_url="https://www.facebook.com/stories/fb_page_r/story_7001/",
            post_format="story",
            content_type="story",
        )
        db = get_db_manager().get_async_db()
        await db[Collections.PUBLISH_JOBS].update_one(
            {"_id": to_object_id(story_pub)},
            {
                "$set": {
                    "provider_ids": {
                        "page_id": "fb_page_r",
                        "story_id": "story_7001",
                        "photo_id": "story_photo_7001",
                        "publication_type": "story",
                    }
                }
            },
        )

        # Verify _apply_terminal_or_processing_outcome persists provider_ids from PublishOutcome.extra
        persist_job_id, persist_post_id = await _seed_published_job(
            user_id=uid,
            account_id=fb_acct,
            platform=SocialPlatform.FACEBOOK,
            account_type=AccountType.FACEBOOK_PAGE,
            username="fbpagereconcile",
            display_name="FB Reconcile",
            external_post_id="pending_tmp",
            external_post_url="",
            post_format="reel",
            content_type="reel",
        )
        sync_db = get_db_manager().get_sync_db()
        persist_job_doc = sync_db[Collections.PUBLISH_JOBS].find_one({"_id": to_object_id(persist_job_id)})
        assert persist_job_doc is not None
        with patch("app.workers.publish_tasks._schedule_initial_analytics_sync"):
            _apply_terminal_or_processing_outcome(
                db=sync_db,
                redis_mgr=get_redis_manager(),
                settings=get_settings(),
                adapter=FacebookAdapter(get_settings()),
                job=persist_job_doc,
                job_id=persist_job_id,
                user_id=to_object_id(uid),
                post_id=to_object_id(persist_post_id),
                operation_id=persist_job_doc["operation_id"],
                platform=SocialPlatform.FACEBOOK,
                attempt_num=1,
                started_at=utc_now(),
                duration_ms=250,
                outcome=PublishOutcome(
                    success=True,
                    external_post_id="fb_page_r_8881",
                    external_post_url="https://www.facebook.com/reel/8880",
                    extra={
                        "provider_ids": {
                            "page_id": "fb_page_r",
                            "video_id": "8880",
                            "reel_id": "8880",
                            "page_post_id": "fb_page_r_8881",
                            "publication_type": "reel",
                        }
                    },
                ),
                called_directly=False,
                task_always_eager=True,
            )
        persisted_doc = await db[Collections.PUBLISH_JOBS].find_one({"_id": to_object_id(persist_job_id)})
        assert persisted_doc is not None
        assert persisted_doc["provider_ids"]["video_id"] == "8880"
        assert persisted_doc["provider_ids"]["page_post_id"] == "fb_page_r_8881"

        async def _mock_fb_reconcile_get(self: Any, url: str, **kwargs: Any) -> Any:
            if not str(url).startswith("https://"):
                return await _ORIG_ASYNC_GET(self, url, **kwargs)
            params = kwargs.get("params") or {}
            fields = str(params.get("fields", ""))
            # Bare numeric photo node queried as generic post node -> triggers Meta Error #12
            if url.endswith("/900100001"):
                if "page_story_id" in fields:
                    return _mock_resp(
                        200,
                        {
                            "id": "900100001",
                            "page_story_id": "fb_page_r_9002",
                            "link": "https://www.facebook.com/fb_page_r/photos/900100001",
                        },
                    )
                return _mock_resp(
                    400,
                    {
                        "error": {
                            "code": 12,
                            "message": "(#12) singular statuses API is deprecated for versions v2.4 and higher",
                        }
                    },
                )
            if url.endswith("/fb_page_r_9002/insights"):
                metric = str(params.get("metric", ""))
                if "post_reactions_by_type_total" in metric:
                    return _mock_resp(200, {"data": []})
                return _mock_resp(
                    200,
                    {
                        "data": [
                            {"name": "post_impressions_unique", "values": [{"value": 120}]},
                            {"name": "post_media_view", "values": [{"value": 180}]},
                            {"name": "post_clicks", "values": [{"value": 14}]},
                        ]
                    },
                )
            if url.endswith("/fb_page_r_9002"):
                if "reactions.type(" in fields:
                    return _mock_resp(
                        200,
                        {
                            "id": "fb_page_r_9002",
                            "r_like": {"summary": {"total_count": 8}},
                            "r_love": {"summary": {"total_count": 3}},
                            "r_wow": {"summary": {"total_count": 0}},
                            "r_haha": {"summary": {"total_count": 0}},
                            "r_sad": {"summary": {"total_count": 0}},
                            "r_angry": {"summary": {"total_count": 0}},
                        },
                    )
                return _mock_resp(
                    200,
                    {
                        "id": "fb_page_r_9002",
                        "permalink_url": "https://www.facebook.com/fb_page_r/posts/9002",
                        "created_time": "2026-12-10T10:00:00+0000",
                        "shares": {"count": 4},
                        "comments": {"summary": {"total_count": 2}},
                        "reactions": {"summary": {"total_count": 11}},
                    },
                )
            if url.endswith("/fb_page_r/stories"):
                return _mock_resp(
                    200,
                    {
                        "data": [
                            {
                                "post_id": "story_7001",
                                "status": "PUBLISHED",
                                "media_type": "image",
                                "url": "https://www.facebook.com/stories/fb_page_r/story_7001/",
                            }
                        ]
                    },
                )
            return _mock_resp(404, {"error": {"code": 100, "message": "Unknown"}})

        with patch("httpx.AsyncClient.get", new=_mock_fb_reconcile_get):
            res = await client.get(f"/api/v1/history/{photo_pub}/insights", headers=headers)
            assert res.status_code == 200, res.text
            d = res.json()["data"]
            assert d["overview"]["views"] == 180
            assert d["overview"]["accounts_reached"] == 120
            assert d["engagement"]["likes"] == 11
            assert d["engagement"]["shares"] == 4
            assert d["platform_metrics"]["clicks"] == 14
            assert d["platform_metrics"]["reactions_breakdown"] == {"like": 8, "love": 3}

            story_res = await client.get(f"/api/v1/history/{story_pub}/insights", headers=headers)
            assert story_res.status_code == 200, story_res.text
            sd = story_res.json()["data"]
            assert sd["content_type"] == "story"
            assert sd["permission_required"] is False

        # Reconciled provider_ids persisted on publish_jobs without manual intervention
        reconciled_job = await db[Collections.PUBLISH_JOBS].find_one({"_id": to_object_id(photo_pub)})
        assert reconciled_job is not None
        assert reconciled_job["provider_ids"]["page_post_id"] == "fb_page_r_9002"
        assert reconciled_job["provider_ids"]["photo_id"] == "900100001"

        # Story status check & delete use edge /stories & underlying photo_id cleanly
        def _mock_fb_sync_get(self: Any, url: str, **kwargs: Any) -> MagicMock:
            if url.endswith("/fb_page_r/stories"):
                return _mock_resp(200, {"data": [{"post_id": "story_7001", "status": "PUBLISHED"}]})
            return _mock_resp(200, {"id": "fb_page_r_9002", "permalink_url": "https://www.facebook.com/fb_page_r/posts/9002"})

        with patch("httpx.Client.get", new=_mock_fb_sync_get):
            st_sync = await client.post(f"/api/v1/history/{story_pub}/sync-status", headers=headers)
            assert st_sync.status_code == 200
            assert st_sync.json()["data"]["publication_status"] == PublicationStatus.PUBLISHED.value

        deleted_targets: list[str] = []

        def _mock_fb_delete(self: Any, url: str, **kwargs: Any) -> MagicMock:
            deleted_targets.append(url)
            return _mock_resp(200, {"success": True})

        with patch("httpx.Client.delete", new=_mock_fb_delete):
            del_story = await client.post(
                f"/api/v1/history/{story_pub}/delete",
                headers=headers,
                json={"mode": "delete_from_social", "confirm": True},
            )
            assert del_story.status_code == 200
            assert del_story.json()["data"]["deleted_from_provider"] is True
        assert any(t.endswith("/story_photo_7001") for t in deleted_targets)


@pytest.mark.asyncio
async def test_youtube_analytics_v2_split_fallback_brand_channel_and_token_expiry(
    test_app: Any,
) -> None:
    """Tests YT Brand Channel ID fallback, HTTP 400 split metric fallback, engagedViews, missing scope warning, and invalid_grant expiry."""
    from app.core.exceptions import UnauthorizedException
    from app.services.token_service import TokenService

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://testserver"
    ) as client:
        uid, headers = await _register_verified_user(client, "yt_v2_adv@example.com")
        # Channel A: has full yt-analytics.readonly scope
        yt_full = await _seed_account(
            user_id=uid,
            platform=SocialPlatform.YOUTUBE,
            account_type=AccountType.YOUTUBE_CHANNEL,
            platform_account_id="UC_BRAND_1",
            username="@ytbrand",
            display_name="YT Brand",
            access_token="yt_tok_full",
            scopes=[
                "https://www.googleapis.com/auth/youtube.readonly",
                "https://www.googleapis.com/auth/yt-analytics.readonly",
            ],
        )
        # Channel B: missing yt-analytics.readonly scope
        yt_noscope = await _seed_account(
            user_id=uid,
            platform=SocialPlatform.YOUTUBE,
            account_type=AccountType.YOUTUBE_CHANNEL,
            platform_account_id="UC_NOSCOPE_1",
            username="@ytnoscope",
            display_name="YT NoScope",
            access_token="yt_tok_noscope",
            scopes=["https://www.googleapis.com/auth/youtube.readonly"],
        )
        db = get_db_manager().get_async_db()
        encryptor = TokenEncryptor(get_settings())

        pub_full, _ = await _seed_published_job(
            user_id=uid,
            account_id=yt_full,
            platform=SocialPlatform.YOUTUBE,
            account_type=AccountType.YOUTUBE_CHANNEL,
            username="@ytbrand",
            display_name="YT Brand",
            external_post_id="vid_brand_1",
            external_post_url="https://www.youtube.com/watch?v=vid_brand_1",
            post_format="video",
            content_type="video",
        )
        pub_noscope, _ = await _seed_published_job(
            user_id=uid,
            account_id=yt_noscope,
            platform=SocialPlatform.YOUTUBE,
            account_type=AccountType.YOUTUBE_CHANNEL,
            username="@ytnoscope",
            display_name="YT NoScope",
            external_post_id="vid_noscope_1",
            external_post_url="https://www.youtube.com/watch?v=vid_noscope_1",
            post_format="video",
            content_type="video",
        )

        async def _mock_yt_adv(self: Any, url: str, **kwargs: Any) -> Any:
            if not str(url).startswith("https://"):
                return await _ORIG_ASYNC_GET(self, url, **kwargs)
            params = kwargs.get("params") or {}
            if "googleapis.com/youtube/v3/videos" in url:
                vid_id = str(params.get("id", "vid_brand_1"))
                ch_id = "UC_NOSCOPE_1" if "noscope" in vid_id else "UC_BRAND_1"
                return _mock_resp(
                    200,
                    {
                        "items": [
                            {
                                "id": vid_id,
                                "snippet": {"channelId": ch_id, "publishedAt": "2026-12-01T00:00:00Z"},
                                "contentDetails": {"duration": "PT3M20S"},
                                "status": {"privacyStatus": "public", "uploadStatus": "processed"},
                                "statistics": {"viewCount": "1400", "likeCount": "95", "commentCount": "12"},
                            }
                        ]
                    },
                )
            if "youtubeanalytics.googleapis.com/v2/reports" in url:
                filters = str(params.get("filters", ""))
                # Channel without yt-analytics.readonly -> return 403
                if "vid_noscope_1" in filters:
                    return _mock_resp(403, {"error": {"code": 403, "message": "Forbidden"}})
                # Prefer channel==UC_BRAND_1 first -> simulate Brand Account permission requiring channel==MINE fallback
                if params.get("ids") == "channel==UC_BRAND_1":
                    return _mock_resp(403, {"error": {"code": 403, "message": "Use channel==MINE"}})
                dims = str(params.get("dimensions", ""))
                metrics = str(params.get("metrics", ""))
                if not dims:
                    if metrics == "engagedViews":
                        return _mock_resp(
                            200,
                            {"columnHeaders": [{"name": "engagedViews"}], "rows": [[1120]]},
                        )
                    # Combined full batch fails HTTP 400 -> must split into smaller metric groups cleanly
                    if "," in metrics and "averageViewPercentage" in metrics and "subscribersGained" in metrics:
                        return _mock_resp(400, {"error": {"code": 400, "message": "Unsupported metric combo"}})
                    # Split group responses
                    headers_list = [{"name": m.strip()} for m in metrics.split(",") if m.strip()]
                    vals: dict[str, Any] = {
                        "views": 1400,
                        "likes": 95,
                        "comments": 12,
                        "shares": 19,
                        "estimatedMinutesWatched": 420,
                        "averageViewDuration": 95,
                        "averageViewPercentage": 47.5,
                        "subscribersGained": 7,
                        "subscribersLost": 1,
                    }
                    return _mock_resp(
                        200,
                        {
                            "columnHeaders": headers_list,
                            "rows": [[vals[h["name"]] for h in headers_list]],
                        },
                    )
                if dims == "day":
                    return _mock_resp(
                        200,
                        {
                            "columnHeaders": [
                                {"name": "day"},
                                {"name": "views"},
                                {"name": "likes"},
                                {"name": "comments"},
                                {"name": "shares"},
                                {"name": "estimatedMinutesWatched"},
                            ],
                            "rows": [["2026-12-01", 1400, 95, 12, 19, 420]],
                        },
                    )
                if dims == "insightTrafficSourceType":
                    return _mock_resp(200, {"rows": [["YT_SEARCH", 900, 300], ["SUGGESTED", 500, 120]]})
                if dims == "country":
                    return _mock_resp(200, {"rows": [["IN", 1000], ["US", 400]]})
            return _mock_resp(200, {})

        with patch("httpx.AsyncClient.get", new=_mock_yt_adv):
            res_full = await client.get(f"/api/v1/history/{pub_full}/insights", headers=headers)
            assert res_full.status_code == 200, res_full.text
            fd = res_full.json()["data"]
            assert fd["youtube_metrics"]["engaged_views"] == 1120
            assert fd["youtube_metrics"]["estimated_minutes_watched"] == 420
            assert fd["youtube_metrics"]["shares"] == 19
            assert fd["youtube_metrics"]["net_subscribers"] == 6
            assert fd["views_breakdown"]["top_sources_supported"] is True
            assert fd["views_breakdown"]["top_sources"][0]["label"] == "YouTube Search"
            assert fd["permission_required"] is False

            # Channel B missing yt-analytics.readonly -> Data API v3 stats preserved AND permission_required=True!
            res_noscope = await client.get(f"/api/v1/history/{pub_noscope}/insights", headers=headers)
            assert res_noscope.status_code == 200, res_noscope.text
            nsd = res_noscope.json()["data"]
            assert nsd["overview"]["views"] == 1400
            assert nsd["permission_required"] is True
            assert any("yt-analytics.readonly" in p for p in nsd["missing_permissions"])

        # Expire access token on Channel B, then verify invalid_grant marks account EXPIRED and raises UnauthorizedException
        await db[Collections.OAUTH_CONNECTIONS].update_one(
            {"social_account_id": to_object_id(yt_noscope)},
            {
                "$set": {
                    "refresh_token_encrypted": encryptor.encrypt("fake_refresh_tok"),
                    "token_expires_at": utc_now() - timedelta(minutes=5),
                }
            },
        )

        async def _mock_oauth_invalid_grant(self: Any, url: str, **kwargs: Any) -> MagicMock:
            return _mock_resp(400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."})

        from app.core.redis import get_redis_manager

        token_svc = TokenService(redis_mgr=get_redis_manager(), settings=get_settings())
        acct_before = await db[Collections.SOCIAL_ACCOUNTS].find_one({"_id": to_object_id(yt_noscope)})
        assert acct_before is not None
        with patch("httpx.AsyncClient.post", new=_mock_oauth_invalid_grant):
            with pytest.raises(UnauthorizedException):
                await token_svc.get_valid_access_token_async(
                    db, user_id=to_object_id(uid), account=acct_before
                )

        acct_after = await db[Collections.SOCIAL_ACCOUNTS].find_one({"_id": to_object_id(yt_noscope)})
        assert acct_after is not None
        assert acct_after["status"] == ConnectionStatus.EXPIRED.value

