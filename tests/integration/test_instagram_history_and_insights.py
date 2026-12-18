"""Integration tests for Instagram location fallback, publishing history, full insights, trends, comments, and Celery sync."""

import asyncio
import json
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from app.core.database import Collections, get_db_manager, to_object_id
from app.core.encryption import TokenEncryptor
from app.core.redis import get_redis_manager
from app.enums.media import MediaStatus, MediaType
from app.enums.post import PostStatus, PublishJobStatus
from app.enums.social import AccountType, ConnectionStatus, SocialPlatform
from app.utils.time import utc_now
from app.workers.scheduled_tasks import sync_recent_analytics
from bson import ObjectId
from httpx import AsyncClient


def _mock_graph_resp(
    status_code: int,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    encoded = json.dumps(payload).encode("utf-8")
    resp.content = encoded
    resp.text = encoded.decode("utf-8")
    resp.json.return_value = payload
    resp.headers = httpx.Headers(headers or {})
    return resp


async def _seed_social_account(
    *,
    user_id: str,
    platform: SocialPlatform,
    account_type: AccountType,
    username: str,
    platform_account_id: str,
    access_token: str,
    scopes: list[str] | None = None,
    status: ConnectionStatus = ConnectionStatus.CONNECTED,
) -> str:
    db = get_db_manager().get_async_db()
    now = utc_now()
    uid = to_object_id(user_id)
    acct_scopes = scopes or (
        [
            "instagram_basic",
            "instagram_content_publish",
            "instagram_manage_insights",
            "instagram_manage_comments",
        ]
        if platform == SocialPlatform.INSTAGRAM
        else ["pages_show_list", "pages_read_engagement"]
    )
    acct_res = await db[Collections.SOCIAL_ACCOUNTS].insert_one(
        {
            "user_id": uid,
            "platform": platform.value,
            "account_type": account_type.value,
            "platform_account_id": platform_account_id,
            "username": username,
            "display_name": username,
            "profile_image_url": f"https://cdn.example.com/{username}.jpg",
            "status": status.value,
            "capabilities": {
                "can_publish": True,
                "can_manage_comments": True,
                "can_message": True,
            },
            "scopes": acct_scopes,
            "token_expires_at": now + timedelta(days=30),
            "last_validated_at": now,
            "last_error": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    encryptor = TokenEncryptor()
    await db[Collections.OAUTH_CONNECTIONS].insert_one(
        {
            "user_id": uid,
            "social_account_id": acct_res.inserted_id,
            "platform": platform.value,
            "access_token_encrypted": encryptor.encrypt(access_token),
            "refresh_token_encrypted": None,
            "token_expires_at": now + timedelta(days=30),
            "scopes": acct_scopes,
            "revoked_at": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    return str(acct_res.inserted_id)


async def _seed_media(
    *,
    user_id: str,
    media_type: MediaType,
    filename: str,
    width: int = 1080,
    height: int = 1080,
    duration_seconds: float | None = None,
) -> str:
    db = get_db_manager().get_async_db()
    now = utc_now()
    uid = to_object_id(user_id)
    ext = ".mp4" if media_type == MediaType.VIDEO else ".jpg"
    mime = "video/mp4" if media_type == MediaType.VIDEO else "image/jpeg"
    res = await db[Collections.MEDIA].insert_one(
        {
            "user_id": uid,
            "folder_id": None,
            "filename": filename,
            "object_key": f"users/{uid}/media/{ObjectId()}{ext}",
            "thumbnail_key": f"users/{uid}/thumbs/{ObjectId()}.jpg",
            "processed_key": None,
            "media_type": media_type,
            "mime_type": mime,
            "file_size_bytes": 240_000,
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
    )
    return str(res.inserted_id)


async def _seed_ig_publication(
    *,
    user_id: str,
    social_account_id: str,
    username: str,
    post_id: ObjectId | None = None,
    post_format: str = "post",
    media_items: list[dict[str, Any]] | None = None,
    caption: str = "Instagram campaign caption #socialsphere",
    status: PublishJobStatus = PublishJobStatus.PUBLISHED,
    external_post_id: str | None = "179000000001",
    creation_id: str | None = "ctr_9990001",
    external_post_url: str | None = None,
    completed_at: datetime | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> tuple[str, str]:
    db = get_db_manager().get_async_db()
    uid = to_object_id(user_id)
    acct_oid = to_object_id(social_account_id)
    now = utc_now()
    pub_time = completed_at or (now - timedelta(hours=2))

    if post_id is None:
        post_res = await db[Collections.POSTS].insert_one(
            {
                "user_id": uid,
                "title": caption[:40],
                "description": caption,
                "status": PostStatus.PUBLISHED.value
                if status == PublishJobStatus.PUBLISHED
                else PostStatus.FAILED.value,
                "target_account_ids": [acct_oid],
                "media_ids": [],
                "post_format": post_format,
                "version": 1,
                "created_at": pub_time,
                "updated_at": pub_time,
            }
        )
        post_oid = post_res.inserted_id
    else:
        post_oid = post_id

    existing_var = await db[Collections.POST_VARIANTS].find_one(
        {"post_id": post_oid, "social_account_id": acct_oid}
    )
    if existing_var is not None:
        variant_oid = existing_var["_id"]
    else:
        var_res = await db[Collections.POST_VARIANTS].insert_one(
            {
                "user_id": uid,
                "post_id": post_oid,
                "social_account_id": acct_oid,
                "platform": SocialPlatform.INSTAGRAM.value,
                "caption": caption,
                "hashtags": [],
                "post_format": post_format,
                "created_at": pub_time,
                "updated_at": pub_time,
            }
        )
        variant_oid = var_res.inserted_id

    default_media = [
        {
            "id": str(ObjectId()),
            "media_type": "video" if post_format == "reel" else "image",
            "mime_type": "video/mp4" if post_format == "reel" else "image/jpeg",
            "filename": "reel.mp4" if post_format == "reel" else "photo.jpg",
            "object_key": f"users/{uid}/media/sample_{ObjectId().binary.hex()}.jpg",
            "width": 1080,
            "height": 1920 if post_format in ("reel", "story") else 1080,
            "duration_seconds": 28.0 if post_format == "reel" else None,
        }
    ]
    job_res = await db[Collections.PUBLISH_JOBS].insert_one(
        {
            "user_id": uid,
            "post_id": post_oid,
            "variant_id": variant_oid,
            "social_account_id": acct_oid,
            "platform": SocialPlatform.INSTAGRAM.value,
            "operation_id": f"op_{ObjectId()}",
            "idempotency_key": f"idem_{ObjectId()}",
            "status": status.value,
            "external_post_id": external_post_id,
            "creation_id": creation_id,
            "external_post_url": external_post_url,
            "attempt_count": 1,
            "max_attempts": 3,
            "error_code": error_code,
            "error_message": error_message,
            "snapshot": {
                "post_format": post_format,
                "caption": caption,
                "username": username,
                "display_name": username,
                "media_objects": media_items if media_items is not None else default_media,
            },
            "started_at": pub_time,
            "completed_at": pub_time if status == PublishJobStatus.PUBLISHED else None,
            "created_at": pub_time,
            "updated_at": pub_time,
        }
    )
    return str(job_res.inserted_id), str(post_oid)


def _metric_scalar(name: str, value: int | float, *, use_values: bool = False) -> dict[str, Any]:
    if use_values:
        return {"name": name, "period": "lifetime", "values": [{"value": value}]}
    return {"name": name, "period": "lifetime", "total_value": {"value": value}}


def _metric_breakdown(name: str, pairs: list[tuple[str, int]]) -> dict[str, Any]:
    return {
        "name": name,
        "period": "lifetime",
        "total_value": {
            "breakdowns": [
                {
                    "results": [
                        {"dimension_values": [label], "value": val}
                        for label, val in pairs
                    ]
                }
            ]
        },
    }


@pytest.mark.asyncio
async def test_instagram_location_search_auth_error_guidance_and_fb_fallback(
    client: AsyncClient,
    verified_user_factory: Any,
) -> None:
    """Ensure raw Meta '(Authorization Error)' maps to clear Page Public Metadata Access guidance,
    and falls back to a connected Facebook token when available."""
    user = await verified_user_factory(email="ig_loc@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]

    await _seed_social_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="kakinada_creator",
        platform_account_id="17841400001111",
        access_token="tok_ig_no_places",
    )

    orig_get = httpx.AsyncClient.get

    async def _fake_get_denied(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any) -> Any:
        if "graph.facebook.com" in str(url) and "pages/search" in str(url):
            return _mock_graph_resp(
                400,
                {
                    "error": {
                        "message": "(#100) Authorization Error",
                        "type": "OAuthException",
                        "code": 100,
                    }
                },
            )
        return await orig_get(self, url, *args, **kwargs)

    with patch.object(httpx.AsyncClient, "get", _fake_get_denied):
        resp = await client.get(
            "/api/v1/integrations/instagram/locations/search?q=kakinada",
            headers=headers,
        )

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["supported"] is False
    assert data["items"] == []
    assert "Page Public Metadata Access" in data["reason"]
    assert "(Authorization Error)" not in data["reason"]

    # Now connect a Facebook account whose token succeeds for pages/search fallback
    await _seed_social_account(
        user_id=uid,
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        username="kakinada_page",
        platform_account_id="100200300400",
        access_token="tok_fb_places_ok",
    )

    async def _fake_get_fb_fallback(
        self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any
    ) -> Any:
        if "graph.facebook.com" in str(url) and "pages/search" in str(url):
            tok = (kwargs.get("params") or {}).get("access_token")
            if tok == "tok_fb_places_ok":
                return _mock_graph_resp(
                    200,
                    {
                        "data": [
                            {
                                "id": "106078429431815",
                                "name": "Kakinada, Andhra Pradesh",
                                "location": {"city": "Kakinada", "country": "India"},
                                "category": "City",
                            }
                        ]
                    },
                )
            return _mock_graph_resp(
                400,
                {"error": {"message": "Authorization Error", "code": 1}},
            )
        return await orig_get(self, url, *args, **kwargs)

    with patch.object(httpx.AsyncClient, "get", _fake_get_fb_fallback):
        resp_fb = await client.get(
            "/api/v1/integrations/instagram/locations/search?q=kakinada",
            headers=headers,
        )

    assert resp_fb.status_code == 200, resp_fb.text
    fb_data = resp_fb.json()["data"]
    assert fb_data["supported"] is True
    assert len(fb_data["items"]) == 1
    assert fb_data["items"][0]["id"] == "106078429431815"
    assert fb_data["items"][0]["name"] == "Kakinada, Andhra Pradesh"


@pytest.mark.asyncio
async def test_instagram_insights_post_carousel_reel_and_zero_metrics(
    client: AsyncClient,
    verified_user_factory: Any,
) -> None:
    """Verify Graph v22.0 metrics across Post, Carousel, Reel, and genuine zero breakdown behavior."""
    owner = await verified_user_factory(email="ig_formats@example.com")
    headers = owner["headers"]
    uid = owner["user"]["id"]

    ig_acct_id = await _seed_social_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="brand.studio",
        platform_account_id="1784145550001",
        access_token="tok_brand_studio",
    )

    m_img1 = await _seed_media(user_id=uid, media_type=MediaType.IMAGE, filename="slide1.jpg")
    m_img2 = await _seed_media(user_id=uid, media_type=MediaType.IMAGE, filename="slide2.jpg")
    m_vid = await _seed_media(
        user_id=uid,
        media_type=MediaType.VIDEO,
        filename="reel.mp4",
        width=1080,
        height=1920,
        duration_seconds=42.0,
    )

    pub_post, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=ig_acct_id,
        username="brand.studio",
        post_format="post",
        media_items=[{"id": m_img1, "media_type": "image", "mime_type": "image/jpeg", "filename": "slide1.jpg"}],
        caption="Single Photo Launch",
        external_post_id="ext_post_100",
        creation_id="ctr_post_100",
        external_post_url=None,
    )
    pub_carousel, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=ig_acct_id,
        username="brand.studio",
        post_format="post",
        media_items=[
            {"id": m_img1, "media_type": "image", "mime_type": "image/jpeg", "filename": "slide1.jpg"},
            {"id": m_img2, "media_type": "image", "mime_type": "image/jpeg", "filename": "slide2.jpg"},
        ],
        caption="Multi Slide Carousel",
        external_post_id="ext_carousel_200",
        creation_id="ctr_carousel_200",
    )
    pub_reel, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=ig_acct_id,
        username="brand.studio",
        post_format="reel",
        media_items=[{"id": m_vid, "media_type": "video", "mime_type": "video/mp4", "filename": "reel.mp4"}],
        caption="Product Teaser Reel",
        external_post_id="ext_reel_300",
        creation_id="ctr_reel_300",
    )
    pub_zero, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=ig_acct_id,
        username="brand.studio",
        post_format="post",
        caption="Zero Metric Edge Case",
        external_post_id="ext_zero_400",
        creation_id="ctr_zero_400",
    )

    queried_urls: list[str] = []
    orig_get = httpx.AsyncClient.get

    async def _fake_graph_get(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any) -> Any:
        url_str = str(url)
        if "graph.facebook.com" not in url_str:
            return await orig_get(self, url, *args, **kwargs)
        queried_urls.append(url_str)
        params = kwargs.get("params") or {}
        metric_q = str(params.get("metric") or "")
        breakdown_q = str(params.get("breakdown") or "")

        # Container creation IDs must NEVER be queried for insights
        assert "ctr_" not in url_str

        # 1. Media node fields
        if url_str.endswith("/ext_post_100"):
            return _mock_graph_resp(
                200,
                {
                    "id": "ext_post_100",
                    "media_type": "IMAGE",
                    "media_product_type": "FEED",
                    "permalink": "https://www.instagram.com/p/C_POST_100/",
                    "media_url": "https://cdn.example.com/ext_post_100.jpg",
                    "like_count": 128,
                    "comments_count": 14,
                },
            )
        if url_str.endswith("/ext_carousel_200"):
            return _mock_graph_resp(
                200,
                {
                    "id": "ext_carousel_200",
                    "media_type": "CAROUSEL_ALBUM",
                    "media_product_type": "FEED",
                    "permalink": "https://www.instagram.com/p/C_CAROUSEL_200/",
                    "like_count": 210,
                    "comments_count": 22,
                    "children": {
                        "data": [
                            {"id": "child_1", "media_type": "IMAGE", "media_url": "https://cdn.example.com/c1.jpg"},
                            {"id": "child_2", "media_type": "IMAGE", "media_url": "https://cdn.example.com/c2.jpg"},
                        ]
                    },
                },
            )
        if url_str.endswith("/ext_reel_300"):
            return _mock_graph_resp(
                200,
                {
                    "id": "ext_reel_300",
                    "media_type": "VIDEO",
                    "media_product_type": "REELS",
                    "permalink": "https://www.instagram.com/reel/C_REEL_300/",
                    "thumbnail_url": "https://cdn.example.com/reel_thumb.jpg",
                    "like_count": 410,
                    "comments_count": 35,
                },
            )
        if url_str.endswith("/ext_zero_400"):
            return _mock_graph_resp(
                200,
                {
                    "id": "ext_zero_400",
                    "media_type": "IMAGE",
                    "media_product_type": "FEED",
                    "permalink": "https://www.instagram.com/p/C_ZERO_400/",
                    "like_count": 0,
                    "comments_count": 0,
                },
            )

        # 2. Insights for ext_post_100 (reposts returns 400 unsupported -> fallback preserves others)
        if "/ext_post_100/insights" in url_str:
            if breakdown_q == "follower_type" and metric_q == "views":
                return _mock_graph_resp(
                    200, {"data": [_metric_breakdown("views", [("FOLLOWER", 900), ("NON_FOLLOWER", 600)])]}
                )
            if breakdown_q == "follower_type" and metric_q == "total_interactions":
                return _mock_graph_resp(
                    200,
                    {
                        "data": [
                            _metric_breakdown("total_interactions", [("FOLLOWER", 150), ("NON_FOLLOWER", 50)])
                        ]
                    },
                )
            if breakdown_q == "surface_type":
                return _mock_graph_resp(
                    200, {"data": [_metric_breakdown("views", [("FEED", 1100), ("PROFILE", 400)])]}
                )
            if metric_q == "profile_activity":
                return _mock_graph_resp(
                    200, {"data": [{"name": "profile_activity", "total_value": {"value": 33, "breakdowns": [{"results": [{"dimension_values": ["PROFILE_VISITS"], "value": 27}, {"dimension_values": ["FOLLOWS"], "value": 6}]}]}}]}
                )
            if "reposts" in metric_q:
                if "," in metric_q:
                    return _mock_graph_resp(400, {"error": {"message": "reposts invalid", "code": 100}})
                return _mock_graph_resp(400, {"error": {"message": "reposts invalid", "code": 100}})
            scalar_db = {
                "views": _metric_scalar("views", 1500),
                "reach": _metric_scalar("reach", 1120, use_values=True),
                "saved": _metric_scalar("saved", 40),
                "shares": _metric_scalar("shares", 18),
                "total_interactions": _metric_scalar("total_interactions", 200),
                "likes": _metric_scalar("likes", 128),
                "comments": _metric_scalar("comments", 14),
                "profile_visits": _metric_scalar("profile_visits", 27),
                "follows": _metric_scalar("follows", 6),
            }
            return _mock_graph_resp(
                200,
                {"data": [scalar_db[m] for m in metric_q.split(",") if m in scalar_db]},
            )

        # 3. Carousel ext_carousel_200
        if "/ext_carousel_200/insights" in url_str:
            if breakdown_q:
                return _mock_graph_resp(400, {"error": {"message": "Breakdown unsupported on carousel", "code": 100}})
            scalar_db = {
                "views": _metric_scalar("views", 2400),
                "reach": _metric_scalar("reach", 1700),
                "saved": _metric_scalar("saved", 55),
                "shares": _metric_scalar("shares", 25),
                "total_interactions": _metric_scalar("total_interactions", 312),
                "likes": _metric_scalar("likes", 210),
                "comments": _metric_scalar("comments", 22),
                "reposts": _metric_scalar("reposts", 0),
                "profile_visits": _metric_scalar("profile_visits", 19),
                "follows": _metric_scalar("follows", 4),
            }
            return _mock_graph_resp(200, {"data": [scalar_db[m] for m in metric_q.split(",") if m in scalar_db]})

        # 4. Reel ext_reel_300
        if "/ext_reel_300/insights" in url_str:
            if breakdown_q:
                return _mock_graph_resp(400, {"error": {"message": "not available", "code": 100}})
            scalar_db = {
                "views": _metric_scalar("views", 9500),
                "reach": _metric_scalar("reach", 7200),
                "likes": _metric_scalar("likes", 410),
                "comments": _metric_scalar("comments", 35),
                "shares": _metric_scalar("shares", 120),
                "saved": _metric_scalar("saved", 90),
                "total_interactions": _metric_scalar("total_interactions", 655),
                "ig_reels_avg_watch_time": _metric_scalar("ig_reels_avg_watch_time", 28_000),
                "ig_reels_video_view_total_time": _metric_scalar("ig_reels_video_view_total_time", 3_600_000),
                "reels_skip_rate": {"name": "reels_skip_rate", "total_value": {"value": 18.5}},
                "clips_replays_count": _metric_scalar("clips_replays_count", 142),
                "reposts": _metric_scalar("reposts", 9),
                "profile_visits": _metric_scalar("profile_visits", 88),
                "follows": _metric_scalar("follows", 21),
            }
            return _mock_graph_resp(200, {"data": [scalar_db[m] for m in metric_q.split(",") if m in scalar_db]})

        # 5. Zero edge case ext_zero_400 (0 views, 0 breakdowns!)
        if "/ext_zero_400/insights" in url_str:
            if breakdown_q == "follower_type":
                return _mock_graph_resp(
                    200, {"data": [_metric_breakdown(metric_q, [("FOLLOWER", 0), ("NON_FOLLOWER", 0)])]}
                )
            if breakdown_q:
                return _mock_graph_resp(200, {"data": []})
            scalar_db = {
                "views": _metric_scalar("views", 0),
                "reach": _metric_scalar("reach", 0),
                "saved": _metric_scalar("saved", 0),
                "shares": _metric_scalar("shares", 0),
                "total_interactions": _metric_scalar("total_interactions", 0),
                "likes": _metric_scalar("likes", 0),
                "comments": _metric_scalar("comments", 0),
                "reposts": _metric_scalar("reposts", 0),
                "profile_visits": _metric_scalar("profile_visits", 0),
                "follows": _metric_scalar("follows", 0),
            }
            return _mock_graph_resp(200, {"data": [scalar_db[m] for m in metric_q.split(",") if m in scalar_db]})

        # 6. Account-level audience demographics on /1784145550001/insights
        if "/1784145550001/insights" in url_str:
            dims = {
                "gender": [("F", 620), ("M", 380)],
                "age": [("25-34", 540), ("18-24", 310), ("35-44", 150)],
                "country": [("IN", 820), ("US", 180)],
                "city": [("Kakinada, Andhra Pradesh", 290), ("Bengaluru, Karnataka", 210)],
            }
            bd_vals = dims.get(breakdown_q, [])
            return _mock_graph_resp(200, {"data": [_metric_breakdown(metric_q, bd_vals)]})

        return _mock_graph_resp(404, {"error": {"message": "Unknown mock path", "code": 100}})

    with patch.object(httpx.AsyncClient, "get", _fake_graph_get):
        # Verify History listing
        hist_resp = await client.get("/api/v1/history?platform=instagram&status=published", headers=headers)
        assert hist_resp.status_code == 200, hist_resp.text
        hist_items = hist_resp.json()["data"]["items"]
        assert len(hist_items) == 4
        assert all(it["insights_eligible"] is True for it in hist_items)

        # Single Post Insights + unsupported reposts resilience + permalink backfill + account demographics
        post_ins = (await client.get(f"/api/v1/history/{pub_post}/insights", headers=headers)).json()["data"]
        assert post_ins["content_type"] == "post"
        assert post_ins["overview"]["views"] == 1500
        assert post_ins["overview"]["accounts_reached"] == 1120
        assert post_ins["overview"]["total_interactions"] == 200
        assert post_ins["overview"]["profile_activity"] == 33
        assert post_ins["engagement"]["likes"] == 128
        assert post_ins["engagement"]["comments"] == 14
        assert post_ins["engagement"]["shares"] == 18
        assert post_ins["engagement"]["saves"] == 40
        assert post_ins["engagement"]["reposts"] is None
        assert post_ins["metric_availability"]["reposts"]["status"] == "unsupported"
        assert post_ins["views_breakdown"]["follower_breakdown"]["followers_pct"] == 60.0
        assert post_ins["views_breakdown"]["follower_breakdown"]["non_followers_pct"] == 40.0
        assert [s["label"] for s in post_ins["views_breakdown"]["top_sources"]] == ["Feed", "Profile"]
        assert post_ins["audience_demographics"]["account_level"] is True
        assert post_ins["audience_demographics"]["eligible"] is True
        assert post_ins["audience_demographics"]["country"][0]["label"] == "IN"
        assert post_ins["permalink"] == "https://www.instagram.com/p/C_POST_100/"

        # Confirm permalink backfilled on DB PublishJob & Trends has only 1 point -> has_enough_points=False
        pub_detail = (await client.get(f"/api/v1/history/{pub_post}", headers=headers)).json()["data"]
        assert pub_detail["external_post_url"] == "https://www.instagram.com/p/C_POST_100/"
        trends_1 = (await client.get(f"/api/v1/history/{pub_post}/insights/trends", headers=headers)).json()["data"]
        assert trends_1["has_enough_points"] is False
        assert len(trends_1["points"]) == 1

        # Carousel Insights (children slides included; parent counts NOT summed with child queries)
        car_ins = (await client.get(f"/api/v1/history/{pub_carousel}/insights", headers=headers)).json()["data"]
        assert car_ins["content_type"] == "carousel"
        assert len(car_ins["provider_media"]["children"]) == 2
        assert car_ins["overview"]["views"] == 2400
        assert car_ins["engagement"]["likes"] == 210

        # Reel Insights (human formatted watch times & explicit retention note)
        reel_ins = (await client.get(f"/api/v1/history/{pub_reel}/insights", headers=headers)).json()["data"]
        assert reel_ins["content_type"] == "reel"
        assert reel_ins["reel_performance"]["applicable"] is True
        assert reel_ins["reel_performance"]["avg_watch_time_ms"] == 28_000
        assert reel_ins["reel_performance"]["avg_watch_time_formatted"] == "28s"
        assert reel_ins["reel_performance"]["total_watch_time_ms"] == 3_600_000
        assert reel_ins["reel_performance"]["total_watch_time_formatted"] == "1h 0m 0s"
        assert reel_ins["reel_performance"]["skip_rate"] == 18.5
        assert reel_ins["reel_performance"]["replays"] == 142
        assert reel_ins["reel_performance"]["retention_curve_supported"] is False

        # Genuine Zero Metrics must NEVER fabricate 100% non-followers!
        zero_ins = (await client.get(f"/api/v1/history/{pub_zero}/insights", headers=headers)).json()["data"]
        assert zero_ins["overview"]["views"] == 0
        assert zero_ins["overview"]["total_interactions"] == 0
        assert zero_ins["views_breakdown"]["follower_breakdown"]["followers_pct"] is None
        assert zero_ins["views_breakdown"]["follower_breakdown"]["non_followers_pct"] is None
        assert zero_ins["interactions_breakdown"]["follower_breakdown"]["followers_pct"] is None
        assert zero_ins["interactions_breakdown"]["follower_breakdown"]["non_followers_pct"] is None


@pytest.mark.asyncio
async def test_instagram_stories_active_expired_preservation_and_insufficient_viewers(
    client: AsyncClient,
    verified_user_factory: Any,
) -> None:
    """Verify active Story navigation metrics, 24h expiry cache preservation, missing snapshot expired state, and <5 viewers."""
    owner = await verified_user_factory(email="ig_stories@example.com")
    headers = owner["headers"]
    uid = owner["user"]["id"]
    now = utc_now()

    ig_acct_id = await _seed_social_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="story.brand",
        platform_account_id="1784145550002",
        access_token="tok_story_brand",
    )

    pub_active, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=ig_acct_id,
        username="story.brand",
        post_format="story",
        caption="Flash Sale Story",
        external_post_id="ext_story_live",
        completed_at=now - timedelta(hours=3),
    )
    pub_expired_empty, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=ig_acct_id,
        username="story.brand",
        post_format="story",
        caption="Old Unsynced Story",
        external_post_id="ext_story_old_unsynced",
        completed_at=now - timedelta(hours=30),
    )
    pub_few_viewers, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=ig_acct_id,
        username="story.brand",
        post_format="story",
        caption="Low Viewers Story",
        external_post_id="ext_story_few",
        completed_at=now - timedelta(hours=1),
    )

    story_has_expired = False
    orig_get = httpx.AsyncClient.get

    async def _fake_story_get(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any) -> Any:
        url_str = str(url)
        if "graph.facebook.com" not in url_str:
            return await orig_get(self, url, *args, **kwargs)
        params = kwargs.get("params") or {}
        metric_q = str(params.get("metric") or "")

        if "/1784145550002/insights" in url_str:
            return _mock_graph_resp(400, {"error": {"message": "Not enough follower data", "code": 100}})

        # Live Story toggles to expired in step 2
        if "ext_story_live" in url_str:
            if story_has_expired:
                return _mock_graph_resp(
                    400, {"error": {"message": "Object with ID 'ext_story_live' does not exist", "code": 100}}
                )
            if url_str.endswith("/ext_story_live"):
                return _mock_graph_resp(
                    200,
                    {
                        "id": "ext_story_live",
                        "media_type": "IMAGE",
                        "media_product_type": "STORY",
                        "media_url": "https://cdn.example.com/story_live.jpg",
                    },
                )
            if metric_q == "navigation":
                return _mock_graph_resp(
                    200,
                    {
                        "data": [
                            _metric_breakdown(
                                "navigation",
                                [("TAP_FORWARD", 14), ("TAP_BACK", 3), ("SWIPE_FORWARD", 5), ("TAP_EXIT", 2)],
                            )
                        ]
                    },
                )
            scalar_db = {
                "views": _metric_scalar("views", 180),
                "reach": _metric_scalar("reach", 145),
                "replies": _metric_scalar("replies", 7),
                "shares": _metric_scalar("shares", 4),
                "total_interactions": _metric_scalar("total_interactions", 11),
                "profile_visits": _metric_scalar("profile_visits", 6),
                "follows": _metric_scalar("follows", 1),
            }
            return _mock_graph_resp(200, {"data": [scalar_db[m] for m in metric_q.split(",") if m in scalar_db]})

        if "ext_story_old_unsynced" in url_str:
            return _mock_graph_resp(
                404, {"error": {"message": "Unsupported get request. Object does not exist", "code": 100}}
            )

        if "ext_story_few" in url_str:
            if url_str.endswith("/ext_story_few"):
                return _mock_graph_resp(
                    200, {"id": "ext_story_few", "media_type": "VIDEO", "media_product_type": "STORY"}
                )
            return _mock_graph_resp(
                400, {"error": {"message": "Not enough viewers to display insights", "code": 10}}
            )

        return _mock_graph_resp(404, {"error": {"message": "unknown", "code": 100}})

    with patch.object(httpx.AsyncClient, "get", _fake_story_get):
        # 1. Active story fetches full live metrics & navigation breakdown
        s_live = (await client.get(f"/api/v1/history/{pub_active}/insights", headers=headers)).json()["data"]
        assert s_live["content_type"] == "story"
        assert s_live["story_status"] == "active"
        assert s_live["data_freshness"] == "fresh"
        assert s_live["overview"]["views"] == 180
        assert s_live["overview"]["replies"] == 7
        assert s_live["story_navigation"]["taps_forward"] == 14
        assert s_live["story_navigation"]["taps_back"] == 3
        assert s_live["story_navigation"]["swipe_forward"] == 5
        assert s_live["story_navigation"]["exits"] == 2
        assert s_live["story_navigation"]["total_navigation"] == 24
        assert s_live["story_navigation"]["viewer_list_supported"] is False

        # 2. Simulate Story aging past 24h and disappearing on Meta -> refresh MUST preserve snapshot!
        story_has_expired = True
        s_expired = (
            await client.post(f"/api/v1/history/{pub_active}/insights/refresh", headers=headers)
        ).json()["data"]
        assert s_expired["story_status"] == "expired"
        assert s_expired["data_freshness"] == "expired_snapshot"
        assert s_expired["overview"]["views"] == 180
        assert s_expired["overview"]["replies"] == 7
        assert s_expired["story_navigation"]["taps_forward"] == 14
        assert s_expired["stale_warning"] is not None

        # 3. Expired Story with NO prior snapshot handles expiry honestly without crashing
        s_old = (await client.get(f"/api/v1/history/{pub_expired_empty}/insights", headers=headers)).json()["data"]
        assert s_old["story_status"] == "expired"
        assert s_old["data_freshness"] == "expired_no_snapshot"
        assert s_old["overview"]["views"] is None

        # 4. <5 viewers Meta error (#10) surfaces clean explanation
        s_few = (await client.get(f"/api/v1/history/{pub_few_viewers}/insights", headers=headers)).json()["data"]
        assert s_few["safe_error"] is not None
        assert "5 viewers" in s_few["safe_error"]


@pytest.mark.asyncio
async def test_instagram_multi_account_isolation_cooldown_errors_trends_and_security(
    client: AsyncClient,
    verified_user_factory: Any,
) -> None:
    """Verify multi-account isolation, refresh cooldown, Meta errors, snapshot trends, and cross-user isolation."""
    owner = await verified_user_factory(email="ig_multi@example.com")
    intruder = await verified_user_factory(email="ig_intruder_hist@example.com")
    headers = owner["headers"]
    uid = owner["user"]["id"]

    ig_a = await _seed_social_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="acct_alpha",
        platform_account_id="17841400008001",
        access_token="tok_acct_a",
    )
    ig_b = await _seed_social_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_CREATOR,
        username="acct_beta",
        platform_account_id="17841400008002",
        access_token="tok_acct_b",
    )
    ig_noperms = await _seed_social_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="acct_noperms",
        platform_account_id="17841400008003",
        access_token="tok_no_ins",
        scopes=["instagram_basic", "instagram_content_publish"],
    )

    shared_post_oid = ObjectId()
    await get_db_manager().get_async_db()[Collections.POSTS].insert_one(
        {
            "_id": shared_post_oid,
            "user_id": to_object_id(uid),
            "title": "Dual Account Post",
            "description": "Same parent post across two IG accounts",
            "status": PostStatus.PUBLISHED.value,
            "target_account_ids": [to_object_id(ig_a), to_object_id(ig_b)],
            "media_ids": [],
            "post_format": "post",
            "version": 1,
            "created_at": utc_now() - timedelta(hours=3),
            "updated_at": utc_now() - timedelta(hours=3),
        }
    )

    pub_a, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=ig_a,
        username="acct_alpha",
        post_id=shared_post_oid,
        external_post_id="ext_alpha_1",
        creation_id="ctr_alpha_1",
    )
    pub_b, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=ig_b,
        username="acct_beta",
        post_id=shared_post_oid,
        external_post_id="ext_beta_2",
        creation_id="ctr_beta_2",
    )
    pub_noperms, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=ig_noperms,
        username="acct_noperms",
        external_post_id="ext_noperms_3",
    )
    pub_failed, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=ig_a,
        username="acct_alpha",
        status=PublishJobStatus.FAILED,
        external_post_id=None,
        error_code="META_MEDIA_ERROR",
        error_message="Media aspect ratio rejected by Instagram",
    )

    seen_token_by_media: list[tuple[str, str]] = []
    alpha_views = 1200
    alpha_mode = "ok"
    orig_get = httpx.AsyncClient.get

    async def _fake_multi_get(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any) -> Any:
        url_str = str(url)
        if "graph.facebook.com" not in url_str:
            return await orig_get(self, url, *args, **kwargs)
        params = kwargs.get("params") or {}
        tok = str(params.get("access_token") or "")
        metric_q = str(params.get("metric") or "")
        breakdown_q = str(params.get("breakdown") or "")

        if "/1784140000" in url_str and "/insights" in url_str:
            return _mock_graph_resp(400, {"error": {"message": "Fewer than 100 followers", "code": 100}})

        if "ext_alpha_1" in url_str:
            seen_token_by_media.append(("ext_alpha_1", tok))
            if alpha_mode == "rate_limit":
                return _mock_graph_resp(429, {"error": {"message": "Rate limit hit", "code": 4}})
            if alpha_mode == "expired_token":
                return _mock_graph_resp(401, {"error": {"message": "Session expired", "code": 190}})
            if url_str.endswith("/ext_alpha_1"):
                return _mock_graph_resp(
                    200, {"id": "ext_alpha_1", "media_type": "IMAGE", "media_product_type": "FEED", "like_count": 90}
                )
            if breakdown_q:
                return _mock_graph_resp(200, {"data": []})
            scalar_db = {
                "views": _metric_scalar("views", alpha_views),
                "reach": _metric_scalar("reach", 950),
                "total_interactions": _metric_scalar("total_interactions", 110),
                "likes": _metric_scalar("likes", 90),
                "comments": _metric_scalar("comments", 10),
                "shares": _metric_scalar("shares", 5),
                "saved": _metric_scalar("saved", 5),
            }
            return _mock_graph_resp(200, {"data": [scalar_db[m] for m in metric_q.split(",") if m in scalar_db]})

        if "ext_beta_2" in url_str:
            seen_token_by_media.append(("ext_beta_2", tok))
            if url_str.endswith("/ext_beta_2"):
                return _mock_graph_resp(
                    200, {"id": "ext_beta_2", "media_type": "IMAGE", "media_product_type": "FEED", "like_count": 4}
                )
            if breakdown_q:
                return _mock_graph_resp(200, {"data": []})
            scalar_db = {
                "views": _metric_scalar("views", 45),
                "reach": _metric_scalar("reach", 38),
                "total_interactions": _metric_scalar("total_interactions", 6),
                "likes": _metric_scalar("likes", 4),
                "comments": _metric_scalar("comments", 1),
                "shares": _metric_scalar("shares", 1),
                "saved": _metric_scalar("saved", 0),
            }
            return _mock_graph_resp(200, {"data": [scalar_db[m] for m in metric_q.split(",") if m in scalar_db]})

        if "ext_noperms_3" in url_str:
            if url_str.endswith("/ext_noperms_3"):
                return _mock_graph_resp(
                    200, {"id": "ext_noperms_3", "media_type": "IMAGE", "media_product_type": "FEED"}
                )
            return _mock_graph_resp(403, {"error": {"message": "Requires instagram_manage_insights", "code": 10}})

        return _mock_graph_resp(404, {"error": {"message": "unknown", "code": 100}})

    with patch.object(httpx.AsyncClient, "get", _fake_multi_get):
        # Isolated per-account retrieval & distinct token use
        ins_a = (await client.get(f"/api/v1/history/{pub_a}/insights", headers=headers)).json()["data"]
        ins_b = (await client.get(f"/api/v1/history/{pub_b}/insights", headers=headers)).json()["data"]
        assert ins_a["connected_account"]["username"] == "acct_alpha"
        assert ins_b["connected_account"]["username"] == "acct_beta"
        assert ins_a["overview"]["views"] == 1200
        assert ins_b["overview"]["views"] == 45
        assert ("ext_alpha_1", "tok_acct_a") in seen_token_by_media
        assert ("ext_beta_2", "tok_acct_b") in seen_token_by_media
        assert ("ext_alpha_1", "tok_acct_b") not in seen_token_by_media
        assert ("ext_beta_2", "tok_acct_a") not in seen_token_by_media

        # First manual refresh succeeds & activates 60s cooldown; second immediate refresh returns 429
        alpha_views = 1350
        r1 = await client.post(f"/api/v1/history/{pub_a}/insights/refresh", headers=headers)
        assert r1.status_code == 200, r1.text
        assert r1.json()["data"]["overview"]["views"] == 1350
        assert r1.json()["data"]["refresh_cooldown_remaining_seconds"] > 0

        r2 = await client.post(f"/api/v1/history/{pub_a}/insights/refresh", headers=headers)
        assert r2.status_code == 429
        assert "Retry-After" in r2.headers

        # Two snapshots with metric change yield chronological trend points with has_enough_points=True
        trends = (await client.get(f"/api/v1/history/{pub_a}/insights/trends", headers=headers)).json()["data"]
        assert trends["has_enough_points"] is True
        assert [p["views"] for p in trends["points"]] == [1200, 1350]
        assert "IST" in trends["points"][0]["label_ist"]

        # Clear cooldown, test 429 rate limit & #190 token expiry preserve cached metrics!
        await get_redis_manager().get_async_client().delete(f"analytics_refresh:{uid}:{pub_a}")
        alpha_mode = "rate_limit"
        r_rl = await client.post(f"/api/v1/history/{pub_a}/insights/refresh", headers=headers)
        assert r_rl.status_code == 200
        assert r_rl.json()["data"]["overview"]["views"] == 1350
        assert r_rl.json()["data"]["data_freshness"] == "stale_cached"

        await get_redis_manager().get_async_client().delete(f"analytics_refresh:{uid}:{pub_a}")
        alpha_mode = "expired_token"
        r_exp = await client.post(f"/api/v1/history/{pub_a}/insights/refresh", headers=headers)
        assert r_exp.status_code == 200
        assert r_exp.json()["data"]["overview"]["views"] == 1350
        assert r_exp.json()["data"]["data_freshness"] == "stale_cached"

        # Missing insights permission (#10) surfaces permission_required=True cleanly
        ins_np = (await client.get(f"/api/v1/history/{pub_noperms}/insights", headers=headers)).json()["data"]
        assert ins_np["permission_required"] is True
        assert "instagram_manage_insights" in ins_np["missing_permissions"]

    # Failed unpublished job cannot load /insights
    assert (await client.get(f"/api/v1/history/{pub_failed}/insights", headers=headers)).status_code == 422

    # Cross-user intruder gets 404 on every history/insights/comments route
    for method, path, body in (
        ("get", f"/api/v1/history/{pub_a}", None),
        ("get", f"/api/v1/history/{pub_a}/insights", None),
        ("post", f"/api/v1/history/{pub_a}/insights/refresh", None),
        ("get", f"/api/v1/history/{pub_a}/insights/trends", None),
        ("get", f"/api/v1/history/{pub_a}/comments", None),
        ("post", f"/api/v1/history/{pub_a}/comments/c_1/reply", {"message": "hack"}),
        ("post", f"/api/v1/history/{pub_a}/comments/c_1/moderate", {"action": "hide", "confirm": False}),
    ):
        req_fn = getattr(client, method)
        res = await (req_fn(path, headers=intruder["headers"], json=body) if body else req_fn(path, headers=intruder["headers"]))
        assert res.status_code == 404, f"{method} {path} returned {res.status_code}"


@pytest.mark.asyncio
async def test_instagram_comments_pagination_reply_moderation_and_celery_sync(
    client: AsyncClient,
    verified_user_factory: Any,
) -> None:
    """Verify comment listing with cursor pagination, reply, hide/unhide/delete confirmation, and Celery sync_recent_analytics."""
    owner = await verified_user_factory(email="ig_comments@example.com")
    headers = owner["headers"]
    uid = owner["user"]["id"]
    now = utc_now()

    ig_acct_id = await _seed_social_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="comm.brand",
        platform_account_id="17841400009001",
        access_token="tok_comm_brand",
    )
    pub_id, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=ig_acct_id,
        username="comm.brand",
        post_format="post",
        external_post_id="ext_comm_1",
        completed_at=now - timedelta(hours=4),
    )
    pub_story_id, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=ig_acct_id,
        username="comm.brand",
        post_format="story",
        external_post_id="ext_story_cron_1",
        completed_at=now - timedelta(hours=2),
    )

    orig_get = httpx.AsyncClient.get
    orig_post = httpx.AsyncClient.post
    orig_delete = httpx.AsyncClient.delete

    async def _fake_get(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any) -> Any:
        url_str = str(url)
        if "graph.facebook.com" not in url_str:
            return await orig_get(self, url, *args, **kwargs)
        params = kwargs.get("params") or {}
        if "/ext_comm_1/comments" in url_str:
            if params.get("after") == "cursor_page_2":
                return _mock_graph_resp(
                    200,
                    {
                        "data": [
                            {
                                "id": "c_2",
                                "text": "Second page comment",
                                "timestamp": "2026-12-14T10:00:00+0000",
                                "hidden": False,
                                "from": {"id": "u_2", "username": "reader_two"},
                            }
                        ],
                        "paging": {},
                    },
                )
            return _mock_graph_resp(
                200,
                {
                    "data": [
                        {
                            "id": "c_1",
                            "text": "Awesome post!",
                            "timestamp": "2026-12-14T09:30:00+0000",
                            "hidden": False,
                            "from": {"id": "u_1", "username": "fan_one"},
                            "replies": {
                                "data": [
                                    {
                                        "id": "r_1",
                                        "text": "Thank you!",
                                        "timestamp": "2026-12-14T09:35:00+0000",
                                        "from": {"username": "comm.brand"},
                                    }
                                ]
                            },
                        }
                    ],
                    "paging": {"cursors": {"after": "cursor_page_2"}, "next": "https://graph.facebook.com/next"},
                },
            )
        if "/17841400009001/insights" in url_str:
            return _mock_graph_resp(400, {"error": {"message": "Fewer than 100 followers", "code": 100}})
        if url_str.endswith("/ext_comm_1"):
            return _mock_graph_resp(200, {"id": "ext_comm_1", "media_type": "IMAGE", "media_product_type": "FEED", "like_count": 55, "comments_count": 2})
        if "/ext_comm_1/insights" in url_str:
            metric_q = str(params.get("metric") or "")
            if params.get("breakdown"):
                return _mock_graph_resp(200, {"data": []})
            return _mock_graph_resp(200, {"data": [_metric_scalar(m, 333) for m in metric_q.split(",")]})
        if url_str.endswith("/ext_story_cron_1"):
            return _mock_graph_resp(200, {"id": "ext_story_cron_1", "media_type": "IMAGE", "media_product_type": "STORY"})
        if "/ext_story_cron_1/insights" in url_str:
            metric_q = str(params.get("metric") or "")
            if metric_q == "navigation":
                return _mock_graph_resp(200, {"data": [_metric_breakdown("navigation", [("TAP_FORWARD", 9)])]})
            return _mock_graph_resp(200, {"data": [_metric_scalar(m, 77) for m in metric_q.split(",")]})
        return _mock_graph_resp(404, {"error": {"message": "not found", "code": 100}})

    async def _fake_post(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any) -> Any:
        url_str = str(url)
        if "graph.facebook.com" not in url_str:
            return await orig_post(self, url, *args, **kwargs)
        if url_str.endswith("/c_1/replies"):
            return _mock_graph_resp(200, {"id": "r_new_99"})
        if url_str.endswith("/c_1"):
            return _mock_graph_resp(200, {"success": True})
        return _mock_graph_resp(404, {"error": {"message": "not found", "code": 100}})

    deleted_ids: list[str] = []

    async def _fake_delete(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any) -> Any:
        url_str = str(url)
        if "graph.facebook.com" not in url_str:
            return await orig_delete(self, url, *args, **kwargs)
        deleted_ids.append(url_str)
        return _mock_graph_resp(200, {"success": True})

    with (
        patch.object(httpx.AsyncClient, "get", _fake_get),
        patch.object(httpx.AsyncClient, "post", _fake_post),
        patch.object(httpx.AsyncClient, "delete", _fake_delete),
    ):
        # Comments listing page 1 & page 2
        c1_resp = (await client.get(f"/api/v1/history/{pub_id}/comments", headers=headers)).json()["data"]
        assert c1_resp["supported"] is True
        assert c1_resp["can_moderate"] is True
        assert c1_resp["has_more"] is True
        assert c1_resp["next_cursor"] == "cursor_page_2"
        assert c1_resp["items"][0]["id"] == "c_1"
        assert c1_resp["items"][0]["replies"][0]["id"] == "r_1"
        assert "IST" in c1_resp["items"][0]["timestamp_ist"]

        c2_resp = (
            await client.get(f"/api/v1/history/{pub_id}/comments?after=cursor_page_2", headers=headers)
        ).json()["data"]
        assert c2_resp["has_more"] is False
        assert c2_resp["items"][0]["id"] == "c_2"

        # Reply
        rep = await client.post(
            f"/api/v1/history/{pub_id}/comments/c_1/reply",
            headers=headers,
            json={"message": "Appreciate your support!"},
        )
        assert rep.status_code == 200
        assert rep.json()["data"]["id"] == "r_new_99"

        # Hide & Unhide
        h_resp = await client.post(
            f"/api/v1/history/{pub_id}/comments/c_1/moderate",
            headers=headers,
            json={"action": "hide", "confirm": False},
        )
        assert h_resp.status_code == 200 and h_resp.json()["data"]["action"] == "hide"

        # Delete without confirm=True MUST be rejected (422)
        del_no_confirm = await client.post(
            f"/api/v1/history/{pub_id}/comments/c_1/moderate",
            headers=headers,
            json={"action": "delete", "confirm": False},
        )
        assert del_no_confirm.status_code == 422
        assert deleted_ids == []

        # Delete with confirm=True succeeds
        del_ok = await client.post(
            f"/api/v1/history/{pub_id}/comments/c_1/moderate",
            headers=headers,
            json={"action": "delete", "confirm": True},
        )
        assert del_ok.status_code == 200
        assert len(deleted_ids) == 1

        # Celery beat sync_recent_analytics prioritizes Story + Post and writes ANALYTICS + ANALYTICS_SNAPSHOTS
        cron_res = await asyncio.to_thread(sync_recent_analytics)
        assert cron_res["synced"] == 2

        db = get_db_manager().get_async_db()
        story_analytics = await db[Collections.ANALYTICS].find_one({"external_post_id": "ext_story_cron_1"})
        assert story_analytics is not None
        assert story_analytics["views"] == 77
        assert story_analytics["taps_forward"] == 9
        snap_count = await db[Collections.ANALYTICS_SNAPSHOTS].count_documents(
            {"publication_id": to_object_id(pub_story_id)}
        )
        assert snap_count >= 1


@pytest.mark.asyncio
async def test_instagram_reconnect_rerequest_preserves_ids_and_clears_permission_warning(
    client: AsyncClient,
    verified_user_factory: Any,
) -> None:
    """Verify live permission checking, incomplete DB scope recovery, Unified Login reconnect with rerequest,
    strict preservation of existing IDs/history/schedules, and no-cooldown retry on permission failures."""
    owner = await verified_user_factory(email="ig_reconn@example.com")
    headers = owner["headers"]
    uid = owner["user"]["id"]
    now = utc_now()

    # Seed two independent IG accounts whose stored DB scopes omit instagram_manage_insights
    acct_a = await _seed_social_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="boppudi.wwi",
        platform_account_id="17841424953136399",
        access_token="tok_a_old",
        scopes=["instagram_basic", "instagram_content_publish", "instagram_manage_comments"],
    )
    acct_b = await _seed_social_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="thesocialsphere.wwi",
        platform_account_id="17841445178909120",
        access_token="tok_b_incomplete_db",
        scopes=["instagram_basic", "instagram_content_publish"],
    )

    pub_a_story, post_a_id = await _seed_ig_publication(
        user_id=uid,
        social_account_id=acct_a,
        username="boppudi.wwi",
        post_format="story",
        caption="Account A Story before reconnect",
        external_post_id="ext_story_perm_a",
        completed_at=now - timedelta(hours=1),
    )
    pub_b_reel, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=acct_b,
        username="thesocialsphere.wwi",
        post_format="reel",
        caption="Account B Reel with stale DB scopes",
        external_post_id="ext_reel_live_b",
        completed_at=now - timedelta(hours=2),
    )

    db = get_db_manager().get_async_db()
    sched_res = await db[Collections.SCHEDULED_POSTS].insert_one(
        {
            "user_id": to_object_id(uid),
            "post_id": to_object_id(post_a_id),
            "schedule_version": 1,
            "scheduled_at_utc": now + timedelta(days=1),
            "timezone": "Asia/Kolkata",
            "status": "scheduled",
            "target_account_ids": [to_object_id(acct_a)],
            "created_at": now,
            "updated_at": now,
        }
    )
    sched_id = sched_res.inserted_id

    orig_get = httpx.AsyncClient.get

    async def _fake_graph_get(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any) -> Any:
        url_str = str(url)
        if "graph.facebook.com" not in url_str:
            return await orig_get(self, url, *args, **kwargs)
        params = kwargs.get("params") or {}
        tok = str(params.get("access_token") or "")
        metric_q = str(params.get("metric") or "")

        if url_str.endswith("/oauth/access_token"):
            return _mock_graph_resp(200, {"access_token": "tok_a_reauthorized"})

        if url_str.endswith("/me/permissions"):
            if tok == "tok_a_old":
                return _mock_graph_resp(
                    200,
                    {
                        "data": [
                            {"permission": "instagram_basic", "status": "granted"},
                            {"permission": "instagram_content_publish", "status": "granted"},
                        ]
                    },
                )
            if tok in ("tok_a_reauthorized", "tok_b_incomplete_db"):
                return _mock_graph_resp(
                    200,
                    {
                        "data": [
                            {"permission": "instagram_basic", "status": "granted"},
                            {"permission": "instagram_content_publish", "status": "granted"},
                            {"permission": "instagram_manage_comments", "status": "granted"},
                            {"permission": "instagram_manage_insights", "status": "granted"},
                        ]
                    },
                )

        if url_str.endswith("/me/assigned_instagram_accounts"):
            return _mock_graph_resp(
                200,
                {
                    "data": [
                        {
                            "id": "17841424953136399",
                            "username": "boppudi.wwi",
                            "name": "Boppudi WWI",
                            "account_type": "BUSINESS",
                        },
                        {
                            "id": "17841445178909120",
                            "username": "thesocialsphere.wwi",
                            "name": "Socialsphere WWI",
                            "account_type": "BUSINESS",
                        },
                    ]
                },
            )

        if url_str.endswith("/17841445178909120") or url_str.endswith("/17841424953136399"):
            return _mock_graph_resp(200, {"id": url_str.rsplit("/", 1)[-1], "username": "ok"})

        # Account B token HAS live instagram_manage_insights despite incomplete DB scopes
        if tok == "tok_b_incomplete_db":
            if url_str.endswith("/ext_reel_live_b"):
                return _mock_graph_resp(
                    200,
                    {
                        "id": "ext_reel_live_b",
                        "media_type": "VIDEO",
                        "media_product_type": "REELS",
                        "like_count": 72,
                        "comments_count": 9,
                    },
                )
            if "/ext_reel_live_b/insights" in url_str:
                if params.get("breakdown"):
                    return _mock_graph_resp(200, {"data": []})
                scalar_db = {
                    "views": _metric_scalar("views", 840),
                    "reach": _metric_scalar("reach", 620),
                    "likes": _metric_scalar("likes", 72),
                    "comments": _metric_scalar("comments", 9),
                    "shares": _metric_scalar("shares", 15),
                    "saved": _metric_scalar("saved", 12),
                    "total_interactions": _metric_scalar("total_interactions", 108),
                    "ig_reels_avg_watch_time": _metric_scalar("ig_reels_avg_watch_time", 19_000),
                    "ig_reels_video_view_total_time": _metric_scalar("ig_reels_video_view_total_time", 120_000),
                }
                return _mock_graph_resp(
                    200,
                    {"data": [scalar_db[m] for m in metric_q.split(",") if m in scalar_db]},
                )

        # Account A Story before vs after Reconnect
        if "ext_story_perm_a" in url_str:
            if tok == "tok_a_old":
                return _mock_graph_resp(
                    400,
                    {
                        "error": {
                            "message": "Unsupported get request. Object with ID 'ext_story_perm_a' does not exist, cannot be loaded due to missing permissions",
                            "code": 100,
                            "error_subcode": 33,
                        }
                    },
                )
            if tok == "tok_a_reauthorized":
                if url_str.endswith("/ext_story_perm_a"):
                    return _mock_graph_resp(
                        200,
                        {"id": "ext_story_perm_a", "media_type": "IMAGE", "media_product_type": "STORY"},
                    )
                if "/ext_story_perm_a/insights" in url_str:
                    if metric_q == "navigation":
                        return _mock_graph_resp(
                            200,
                            {"data": [_metric_breakdown("navigation", [("TAP_FORWARD", 12), ("TAP_EXIT", 1)])]},
                        )
                    scalar_db = {
                        "views": _metric_scalar("views", 215),
                        "reach": _metric_scalar("reach", 190),
                        "replies": _metric_scalar("replies", 5),
                        "shares": _metric_scalar("shares", 3),
                        "total_interactions": _metric_scalar("total_interactions", 8),
                    }
                    return _mock_graph_resp(
                        200,
                        {"data": [scalar_db[m] for m in metric_q.split(",") if m in scalar_db]},
                    )

        if "/insights" in url_str and any(igid in url_str for igid in ("17841424953136399", "17841445178909120")):
            return _mock_graph_resp(400, {"error": {"message": "Fewer than 100 followers", "code": 100}})

        return _mock_graph_resp(404, {"error": {"message": "not found", "code": 100}})

    with patch.object(httpx.AsyncClient, "get", _fake_graph_get):
        # 1. Incomplete DB scope list on acct_b must NOT falsely trigger permission error when live Meta token has scope
        b_ins = (await client.get(f"/api/v1/history/{pub_b_reel}/insights", headers=headers)).json()["data"]
        assert b_ins["permission_required"] is False
        assert b_ins["missing_permissions"] == []
        assert b_ins["overview"]["views"] == 840
        assert "instagram_manage_insights" in b_ins["connected_account"]["scopes"]

        # 2. Validate connection refreshes live scopes into MongoDB
        val_resp = await client.post(f"/api/v1/connections/{acct_b}/validate", headers=headers)
        assert val_resp.status_code == 200
        assert "instagram_manage_insights" in val_resp.json()["data"]["scopes"]

        # 3. Account A genuinely lacks instagram_manage_insights on tok_a_old -> detects permission denied even on #100/subcode 33
        a_err = (await client.get(f"/api/v1/history/{pub_a_story}/insights", headers=headers)).json()["data"]
        assert a_err["permission_required"] is True
        assert "instagram_manage_insights" in a_err["missing_permissions"]
        assert a_err["refresh_cooldown_remaining_seconds"] == 0

        # 4. Retry sync after failed permission check must NOT be blocked by a 429 cooldown
        a_retry = await client.post(f"/api/v1/history/{pub_a_story}/insights/refresh", headers=headers)
        assert a_retry.status_code == 200
        assert a_retry.json()["data"]["refresh_cooldown_remaining_seconds"] == 0

        # 5. Reconnect Account A generates Unified Login URL with auth_type=rerequest and config_id
        rec_start = await client.post(
            f"/api/v1/connections/{acct_a}/reconnect",
            headers=headers,
            json={"redirect_path": "/connections/callback", "redirect_to_frontend": False},
        )
        assert rec_start.status_code == 200, rec_start.text
        rec_url = rec_start.json()["data"]["authorization_url"]
        rec_qs = parse_qs(urlparse(rec_url).query)
        assert rec_qs["auth_type"] == ["rerequest"]
        assert "config_id" in rec_qs
        assert "scope" not in rec_qs

        rec_cb = await client.get(
            f"/api/v1/connections/instagram/callback?code=reconn_code_a&state={rec_qs['state'][0]}"
        )
        assert rec_cb.status_code == 200, rec_cb.text
        rec_data = rec_cb.json()["data"]
        assert rec_data["selection_required"] is False
        assert rec_data["insights_permission_granted"] is True
        assert rec_data["connected_accounts"][0]["id"] == acct_a

        # Confirm zero duplicate Instagram accounts + preserved jobs, external_post_id & schedule
        ig_count = await db[Collections.SOCIAL_ACCOUNTS].count_documents(
            {"user_id": to_object_id(uid), "platform": SocialPlatform.INSTAGRAM.value}
        )
        assert ig_count == 2
        job_after = await db[Collections.PUBLISH_JOBS].find_one({"_id": to_object_id(pub_a_story)})
        assert job_after is not None and job_after["external_post_id"] == "ext_story_perm_a"
        sched_after = await db[Collections.SCHEDULED_POSTS].find_one({"_id": sched_id})
        assert sched_after is not None and sched_after["status"] == "scheduled"

        # 6. Opening Insights for Account A after Reconnect auto-clears warning & fetches live Story metrics!
        a_fixed = (await client.get(f"/api/v1/history/{pub_a_story}/insights", headers=headers)).json()["data"]
        assert a_fixed["permission_required"] is False
        assert a_fixed["missing_permissions"] == []
        assert a_fixed["overview"]["views"] == 215
        assert a_fixed["story_navigation"]["taps_forward"] == 12
        assert "instagram_manage_insights" in a_fixed["connected_account"]["scopes"]


@pytest.mark.asyncio
async def test_instagram_partial_interactions_demographics_status_and_zero_history_preview(
    client: AsyncClient,
    verified_user_factory: Any,
) -> None:
    """Verify partial interaction labeling, demographic status separation, zero-value history preview, and story nav fallback."""
    owner = await verified_user_factory(email="ig_partial@example.com")
    headers = owner["headers"]
    uid = owner["user"]["id"]
    now = utc_now()

    acct_no_ins = await _seed_social_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="partial.noins",
        platform_account_id="1784145550011",
        access_token="tok_partial_noins",
        scopes=["instagram_basic", "instagram_content_publish"],
    )
    acct_ok = await _seed_social_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="partial.ok",
        platform_account_id="1784145550012",
        access_token="tok_partial_ok",
    )

    pub_noins, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=acct_no_ins,
        username="partial.noins",
        post_format="post",
        external_post_id="ext_partial_noins",
        completed_at=now - timedelta(hours=2),
    )
    pub_zero, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=acct_ok,
        username="partial.ok",
        post_format="post",
        external_post_id="ext_zero_hist",
        completed_at=now - timedelta(hours=3),
    )
    pub_story_nav_fb, _ = await _seed_ig_publication(
        user_id=uid,
        social_account_id=acct_ok,
        username="partial.ok",
        post_format="story",
        external_post_id="ext_story_nav_fb",
        completed_at=now - timedelta(hours=1),
    )

    orig_get = httpx.AsyncClient.get

    async def _fake_get(self: httpx.AsyncClient, url: Any, *args: Any, **kwargs: Any) -> Any:
        url_str = str(url)
        if "graph.facebook.com" not in url_str:
            return await orig_get(self, url, *args, **kwargs)
        params = kwargs.get("params") or {}
        tok = str(params.get("access_token") or "")
        metric_q = str(params.get("metric") or "")

        if url_str.endswith("/me/permissions"):
            if tok == "tok_partial_noins":
                return _mock_graph_resp(
                    200,
                    {"data": [{"permission": "instagram_basic", "status": "granted"}]},
                )
            return _mock_graph_resp(
                200,
                {
                    "data": [
                        {"permission": "instagram_basic", "status": "granted"},
                        {"permission": "instagram_manage_insights", "status": "granted"},
                    ]
                },
            )

        if url_str.endswith("/ext_partial_noins"):
            return _mock_graph_resp(
                200,
                {
                    "id": "ext_partial_noins",
                    "media_type": "IMAGE",
                    "media_product_type": "FEED",
                    "like_count": 2,
                    "comments_count": 0,
                },
            )

        if url_str.endswith("/ext_zero_hist"):
            return _mock_graph_resp(
                200,
                {
                    "id": "ext_zero_hist",
                    "media_type": "IMAGE",
                    "media_product_type": "FEED",
                    "like_count": 0,
                    "comments_count": 0,
                },
            )
        if "/ext_zero_hist/insights" in url_str:
            if params.get("breakdown"):
                return _mock_graph_resp(200, {"data": []})
            return _mock_graph_resp(
                200, {"data": [_metric_scalar(m, 0) for m in metric_q.split(",")]}
            )

        if url_str.endswith("/ext_story_nav_fb"):
            return _mock_graph_resp(
                200,
                {"id": "ext_story_nav_fb", "media_type": "IMAGE", "media_product_type": "STORY"},
            )
        if "/ext_story_nav_fb/insights" in url_str:
            if metric_q == "navigation":
                if params.get("metric_type") == "total_value":
                    return _mock_graph_resp(400, {"error": {"message": "Invalid metric_type", "code": 100}})
                return _mock_graph_resp(
                    200,
                    {
                        "data": [
                            _metric_breakdown("navigation", [("forward", 8), ("back", 2), ("exited", 1)])
                        ]
                    },
                )
            return _mock_graph_resp(
                200, {"data": [_metric_scalar(m, 35) for m in metric_q.split(",")]}
            )

        if "/1784145550012/insights" in url_str:
            return _mock_graph_resp(200, {"data": []})

        return _mock_graph_resp(404, {"error": {"message": "unknown", "code": 100}})

    with patch.object(httpx.AsyncClient, "get", _fake_get):
        # 1. Partial interactions must be labeled "Available Interactions" and document exact included/excluded fields
        ins_p = (await client.get(f"/api/v1/history/{pub_noins}/insights", headers=headers)).json()["data"]
        assert ins_p["overview"]["total_interactions"] == 2
        assert ins_p["overview"]["interactions_is_calculated"] is True
        assert ins_p["overview"]["interactions_label"] == "Available Interactions"
        assert ins_p["overview"]["interactions_included_metrics"] == ["likes", "comments"]
        assert "likes, comments" in (ins_p["overview"]["interactions_formula_note"] or "")
        assert "shares, saves, reposts" in (ins_p["overview"]["interactions_formula_note"] or "")
        assert ins_p["audience_demographics"]["status"] == "permission_required"

        # 2. Genuine zero metrics must stay 0 (not None) in history analytics_preview, and empty demographics -> insufficient_audience
        ins_z = (await client.get(f"/api/v1/history/{pub_zero}/insights", headers=headers)).json()["data"]
        assert ins_z["overview"]["total_interactions"] == 0
        assert ins_z["audience_demographics"]["status"] == "insufficient_audience"
        hist = (await client.get("/api/v1/history?platform=instagram", headers=headers)).json()["data"]["items"]
        zero_row = next(r for r in hist if r["publication_id"] == pub_zero)
        assert zero_row["analytics_preview"]["total_interactions"] == 0

        # 3. Story navigation retries without metric_type=total_value on #100 and maps forward/back/exited
        ins_s = (await client.get(f"/api/v1/history/{pub_story_nav_fb}/insights", headers=headers)).json()["data"]
        assert ins_s["story_navigation"]["taps_forward"] == 8
        assert ins_s["story_navigation"]["taps_back"] == 2
        assert ins_s["story_navigation"]["exits"] == 1
        assert ins_s["story_navigation"]["total_navigation"] == 11


