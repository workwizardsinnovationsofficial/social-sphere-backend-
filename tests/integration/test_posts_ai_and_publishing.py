import asyncio
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.database import Collections, get_db_manager
from app.core.redis import get_redis_manager
from app.enums.media import MediaStatus, MediaType
from app.enums.post import PostStatus, PublishJobStatus, ScheduledPostStatus
from app.enums.social import AccountType, ConnectionStatus, SocialPlatform
from app.integrations.base import PublishOutcome
from app.services.token_service import TokenService
from app.utils.time import utc_now
from app.workers.scheduled_tasks import (
    process_due_scheduled_posts,
    reconcile_outbox_and_stale_jobs,
)
from bson import ObjectId
from httpx import AsyncClient


async def _seed_connected_account(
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
            "username": username,
            "display_name": f"{username} Display",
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


async def _seed_ready_media(*, user_id: str, media_type: MediaType = MediaType.IMAGE) -> str:
    db = get_db_manager().get_async_db()
    uid = ObjectId(user_id)
    now = utc_now()
    res = await db[Collections.MEDIA].insert_one(
        {
            "user_id": uid,
            "filename": "photo.png" if media_type == MediaType.IMAGE else "clip.mp4",
            "object_key": f"users/{uid}/media/{ObjectId()}.png",
            "media_type": media_type.value,
            "mime_type": "image/png" if media_type == MediaType.IMAGE else "video/mp4",
            "file_size_bytes": 12345,
            "status": MediaStatus.READY.value,
            "width": 1080,
            "height": 1080,
            "duration_seconds": 15.0 if media_type == MediaType.VIDEO else None,
            "created_at": now,
            "updated_at": now,
        }
    )
    return str(res.inserted_id)


@pytest.mark.asyncio
async def test_draft_version_conflict_ai_generation_and_preview_validation(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="ai_preview@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]

    ig_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="ig_shop",
    )
    x_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.X,
        account_type=AccountType.X_USER,
        username="x_shop",
    )
    yt_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.YOUTUBE,
        account_type=AccountType.YOUTUBE_CHANNEL,
        username="yt_shop",
    )
    img_id = await _seed_ready_media(user_id=uid, media_type=MediaType.IMAGE)

    # Create draft with image + IG, X, YouTube
    create_resp = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "title": "Spring Launch",
            "description": "Announcing our eco bottle.",
            "media_ids": [img_id],
            "target_account_ids": [ig_id, x_id, yt_id],
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    post = create_resp.json()["data"]
    post_id = post["id"]
    assert post["version"] == 1

    # Optimistic concurrency version check blocks stale update
    stale_patch = await client.patch(
        f"/api/v1/posts/{post_id}",
        headers=headers,
        json={"version": 99, "description": "Stale edit"},
    )
    assert stale_patch.status_code == 409
    assert stale_patch.json()["error"]["code"] == "VERSION_CONFLICT"

    # Mock Gemini structured batch generation
    async def _mock_gemini(
        self: Any,
        *,
        platforms: list[SocialPlatform],
        prompt_text: str,
        media_items: list[dict[str, Any]],
    ) -> tuple[dict[SocialPlatform, dict[str, Any]], dict[str, int]]:
        out: dict[SocialPlatform, dict[str, Any]] = {}
        for platform in platforms:
            if platform == SocialPlatform.INSTAGRAM:
                out[platform] = {
                    "caption": "Meet our eco bottle!",
                    "hashtags": ["eco", "launch"],
                    "alt_text": "Bottle",
                }
            elif platform == SocialPlatform.X:
                out[platform] = {"text": "Meet our new eco bottle today!"}
            else:
                out[platform] = {
                    "title": "Eco Bottle Launch",
                    "description": "Full story about our bottle.",
                    "tags": ["eco"],
                    "privacy_status": "public",
                }
        return out, {"total_tokens": 150}

    with (
        patch("app.services.ai_service.AIService._call_gemini_batch", new=_mock_gemini),
        patch(
            "app.services.storage_service.R2StorageService.create_presigned_get_url",
            new=AsyncMock(return_value="https://r2.test/signed-media"),
        ),
    ):
        gen_resp = await client.post(f"/api/v1/posts/{post_id}/generate", headers=headers)
        assert gen_resp.status_code == 200, gen_resp.text
        gen_post = gen_resp.json()["data"]
        assert gen_post["version"] == 2
        assert len(gen_post["variants"]) == 3

        # Preview checks: Instagram & X eligible; YouTube ineligible because only image attached (no video!)
        prev_resp = await client.get(f"/api/v1/posts/{post_id}/previews", headers=headers)
        assert prev_resp.status_code == 200
        previews = {p["platform"]: p for p in prev_resp.json()["data"]}
        assert previews["instagram"]["publishing_eligible"] is True
        assert previews["x"]["publishing_eligible"] is True
        assert previews["youtube"]["publishing_eligible"] is False
        assert any(
            "image" in e.lower() or "video" in e.lower()
            for e in previews["youtube"]["validation_errors"]
        )


@pytest.mark.asyncio
async def test_publish_confirmation_idempotency_partial_failure_and_safe_retry(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="pub_flow@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]

    fb_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        username="fb_page",
    )
    x_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.X,
        account_type=AccountType.X_USER,
        username="x_handle",
    )

    post_resp = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "description": "Hello social world!",
            "target_account_ids": [fb_id, x_id],
        },
    )
    post = post_resp.json()["data"]
    post_id = post["id"]

    # Confirmation required!
    no_confirm = await client.post(
        f"/api/v1/posts/{post_id}/publish",
        headers=headers,
        json={"confirm_publish": False, "expected_version": post["version"]},
    )
    assert no_confirm.status_code == 422
    assert no_confirm.json()["error"]["code"] == "CONFIRMATION_REQUIRED"

    fb_calls = 0
    x_calls = 0

    def _fb_publish(self: Any, **kwargs: Any) -> PublishOutcome:
        nonlocal fb_calls
        fb_calls += 1
        return PublishOutcome(
            success=True,
            external_post_id="fb_post_123",
            external_post_url="https://facebook.com/fb_post_123",
            http_status=200,
        )

    def _x_fail_once(self: Any, **kwargs: Any) -> PublishOutcome:
        nonlocal x_calls
        x_calls += 1
        return PublishOutcome(
            success=False,
            http_status=400,
            retryable=False,
            error_code="X_REJECTED",
            error_message="Simulated X rejection",
        )

    with (
        patch(
            "app.integrations.facebook.adapter.FacebookAdapter.publish_post_sync", new=_fb_publish
        ),
        patch("app.integrations.twitter.adapter.XAdapter.publish_post_sync", new=_x_fail_once),
    ):
        pub_resp = await client.post(
            f"/api/v1/posts/{post_id}/publish",
            headers=headers,
            json={
                "confirm_publish": True,
                "expected_version": post["version"],
                "idempotency_key": "client-click-12345",
            },
        )
        assert pub_resp.status_code == 202, pub_resp.text

        # Duplicate publish request with same idempotency_key returns existing operation without re-running!
        dup_pub = await client.post(
            f"/api/v1/posts/{post_id}/publish",
            headers=headers,
            json={
                "confirm_publish": True,
                "expected_version": post["version"],
                "idempotency_key": "client-click-12345",
            },
        )
        assert dup_pub.status_code == 202

    assert fb_calls == 1
    assert x_calls == 1

    status_resp = await client.get(f"/api/v1/posts/{post_id}/status", headers=headers)
    assert status_resp.status_code == 200
    st = status_resp.json()["data"]
    assert st["post_status"] == PostStatus.PARTIALLY_PUBLISHED.value
    assert st["completed_jobs"] == 1
    assert st["failed_jobs"] == 1

    # SSE endpoint returns MongoDB snapshot cleanly
    sse_resp = await client.get(
        f"/api/v1/publishing/posts/{post_id}/events?once=true", headers=headers
    )
    assert sse_resp.status_code == 200
    assert "event: snapshot" in sse_resp.text

    # Retry failed destination ONLY -> Facebook MUST NOT be published again!
    def _x_succeed(self: Any, **kwargs: Any) -> PublishOutcome:
        nonlocal x_calls
        x_calls += 1
        return PublishOutcome(
            success=True,
            external_post_id="tweet_456",
            external_post_url="https://x.com/x_handle/status/tweet_456",
            http_status=201,
        )

    with (
        patch(
            "app.integrations.facebook.adapter.FacebookAdapter.publish_post_sync", new=_fb_publish
        ),
        patch("app.integrations.twitter.adapter.XAdapter.publish_post_sync", new=_x_succeed),
    ):
        retry_resp = await client.post(f"/api/v1/posts/{post_id}/retry", headers=headers)
        assert retry_resp.status_code == 202, retry_resp.text

    assert fb_calls == 1  # Never republished!
    assert x_calls == 2

    final_status = (await client.get(f"/api/v1/posts/{post_id}/status", headers=headers)).json()[
        "data"
    ]
    assert final_status["post_status"] == PostStatus.PUBLISHED.value


@pytest.mark.asyncio
async def test_multi_user_concurrent_publishing_isolation(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    users = [
        await verified_user_factory(email="mu1@example.com"),
        await verified_user_factory(email="mu2@example.com"),
        await verified_user_factory(email="mu3@example.com"),
    ]
    post_ids: list[str] = []
    for idx, u in enumerate(users):
        acct_id = await _seed_connected_account(
            user_id=u["user"]["id"],
            platform=SocialPlatform.LINKEDIN,
            account_type=AccountType.LINKEDIN_PERSON,
            username=f"li_user_{idx}",
        )
        p = await client.post(
            "/api/v1/posts",
            headers=u["headers"],
            json={"description": f"Concurrent post {idx}", "target_account_ids": [acct_id]},
        )
        post_ids.append(p.json()["data"]["id"])

    def _li_pub(self: Any, *, account: dict[str, Any], **kwargs: Any) -> PublishOutcome:
        if "li_user_1" in account["username"]:
            return PublishOutcome(
                success=False,
                http_status=400,
                retryable=False,
                error_code="LI_FAIL",
                error_message="User 2 failure does not affect User 1 or 3",
            )
        return PublishOutcome(
            success=True,
            external_post_id=f"urn:li:share:{account['username']}",
            http_status=201,
        )

    with patch("app.integrations.linkedin.adapter.LinkedInAdapter.publish_post_sync", new=_li_pub):
        responses = await asyncio.gather(
            *[
                client.post(
                    f"/api/v1/posts/{pid}/publish",
                    headers=users[i]["headers"],
                    json={"confirm_publish": True, "expected_version": 1},
                )
                for i, pid in enumerate(post_ids)
            ]
        )
    for r in responses:
        assert r.status_code == 202

    st0 = (
        await client.get(f"/api/v1/posts/{post_ids[0]}/status", headers=users[0]["headers"])
    ).json()["data"]
    st1 = (
        await client.get(f"/api/v1/posts/{post_ids[1]}/status", headers=users[1]["headers"])
    ).json()["data"]
    st2 = (
        await client.get(f"/api/v1/posts/{post_ids[2]}/status", headers=users[2]["headers"])
    ).json()["data"]
    assert st0["post_status"] == PostStatus.PUBLISHED.value
    assert st1["post_status"] == PostStatus.FAILED.value
    assert st2["post_status"] == PostStatus.PUBLISHED.value


@pytest.mark.asyncio
async def test_ambiguous_timeout_marks_unknown_and_worker_crash_recovery(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="crash@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]

    fb_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        username="fb_ambig",
    )
    p = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={"description": "Ambiguous check", "target_account_ids": [fb_id]},
    )
    post_id = p.json()["data"]["id"]

    def _fb_ambiguous(self: Any, **kwargs: Any) -> PublishOutcome:
        return PublishOutcome(
            success=False,
            ambiguous=True,
            error_code="PROVIDER_RESPONSE_LOST",
            error_message="Timeout after POST",
        )

    with patch(
        "app.integrations.facebook.adapter.FacebookAdapter.publish_post_sync", new=_fb_ambiguous
    ):
        pub = await client.post(
            f"/api/v1/posts/{post_id}/publish",
            headers=headers,
            json={"confirm_publish": True, "expected_version": 1},
        )
        assert pub.status_code == 202

    st = (await client.get(f"/api/v1/posts/{post_id}/status", headers=headers)).json()["data"]
    assert st["jobs"][0]["status"] == PublishJobStatus.UNKNOWN.value

    # Cannot blindly retry UNKNOWN job
    retry_unknown = await client.post(f"/api/v1/posts/{post_id}/retry", headers=headers)
    assert retry_unknown.status_code == 422

    # Test stale worker lease crash recovery directly
    db = get_db_manager().get_async_db()
    expired_time = utc_now() - timedelta(minutes=10)
    await db[Collections.PUBLISH_JOBS].insert_one(
        {
            "user_id": ObjectId(uid),
            "post_id": ObjectId(post_id),
            "variant_id": ObjectId(),
            "social_account_id": ObjectId(fb_id),
            "platform": "facebook",
            "operation_id": "crash_op_1",
            "idempotency_key": "crash_op_1:acct",
            "snapshot": {"caption": "mid-publish crash"},
            "status": PublishJobStatus.PUBLISHING.value,
            "lease_expires_at": expired_time,
            "created_at": expired_time,
            "updated_at": expired_time,
        }
    )
    rec = reconcile_outbox_and_stale_jobs()
    assert rec["marked_unknown"] == 1


@pytest.mark.asyncio
async def test_scheduled_publishing_flow(client: AsyncClient, verified_user_factory: Any) -> None:
    user = await verified_user_factory(email="sched@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]

    fb_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        username="fb_sched",
    )
    p = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={"description": "Scheduled launch post", "target_account_ids": [fb_id]},
    )
    post_id = p.json()["data"]["id"]

    future_dt = (utc_now() + timedelta(hours=2)).replace(tzinfo=None).isoformat()
    sched_resp = await client.post(
        f"/api/v1/posts/{post_id}/schedule",
        headers=headers,
        json={
            "scheduled_at": future_dt,
            "timezone": "UTC",
            "expected_version": 1,
            "confirm_schedule": True,
        },
    )
    assert sched_resp.status_code == 200, sched_resp.text
    assert sched_resp.json()["data"]["status"] == ScheduledPostStatus.SCHEDULED.value

    # Move schedule timestamp into the past to simulate due time and run scheduler Beat task
    db = get_db_manager().get_async_db()
    await db[Collections.SCHEDULED_POSTS].update_many(
        {"post_id": ObjectId(post_id)},
        {"$set": {"scheduled_at_utc": utc_now() - timedelta(seconds=30)}},
    )

    with patch(
        "app.integrations.facebook.adapter.FacebookAdapter.publish_post_sync",
        return_value=PublishOutcome(success=True, external_post_id="sched_fb_1", http_status=200),
    ):
        beat_res = process_due_scheduled_posts()
        assert beat_res["triggered"] == 1

    final_st = (await client.get(f"/api/v1/posts/{post_id}/status", headers=headers)).json()["data"]
    assert final_st["post_status"] == PostStatus.PUBLISHED.value


@pytest.mark.asyncio
async def test_facebook_privacy_duplicate_publish_ist_timestamps_and_queued_worker(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="fb_pub_detail@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]

    fb_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        username="fb_page_detail",
    )
    yt_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.YOUTUBE,
        account_type=AccountType.YOUTUBE_CHANNEL,
        username="yt_chan_detail",
    )

    # 1. Default privacy_status is private for YouTube, None for Facebook Page
    create_resp = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "title": "FB & YT Check",
            "description": "Testing Facebook Page publishing details.",
            "target_account_ids": [fb_id, yt_id],
        },
    )
    assert create_resp.status_code == 201
    post = create_resp.json()["data"]
    post_id = post["id"]
    variants_by_plat = {v["platform"]: v for v in post["variants"]}
    assert variants_by_plat["facebook"]["privacy_status"] is None
    assert variants_by_plat["youtube"]["privacy_status"] == "private"

    # 2. Explicitly setting privacy_status='private' on Facebook adds warning without blocking FB publish
    fb_var_id = variants_by_plat["facebook"]["id"]
    upd_var = await client.patch(
        f"/api/v1/posts/{post_id}/variants/{fb_var_id}",
        headers=headers,
        json={"privacy_status": "private"},
    )
    assert upd_var.status_code == 200
    fb_var = next(v for v in upd_var.json()["data"]["variants"] if v["platform"] == "facebook")
    assert fb_var["is_valid"] is True
    assert any("privacy_status" in w for w in fb_var["validation_warnings"])

    # 3. Video URL formatting and empty text guard on FacebookAdapter
    from app.integrations.facebook.adapter import FacebookAdapter

    fb_adapter = FacebookAdapter()
    empty_errs, _ = fb_adapter.validate_post(
        variant={"caption": "   ", "hashtags": []},
        media_items=[],
        account={"account_type": AccountType.FACEBOOK_PAGE.value},
    )
    assert any("require text or media" in e for e in empty_errs)

    vid_resp = MagicMock()
    vid_resp.status_code = 200
    vid_resp.headers = {"x-fb-trace-id": "trace_v1"}
    vid_resp.json.return_value = {"id": "99887766"}
    with patch("httpx.Client.post", return_value=vid_resp):
        vid_out = fb_adapter.publish_post_sync(
            access_token="page_tok",
            account={"platform_account_id": "1492788973918322"},
            snapshot={"caption": "Video test"},
            uploaded_media=[
                {"media_type": MediaType.VIDEO, "download_url": "https://cdn.example.com/clip.mp4"}
            ],
        )
    assert vid_out.success is True
    assert vid_out.external_post_url == "https://www.facebook.com/1492788973918322/videos/99887766"

    # 4. Async queued mode: enqueue without running worker leaves job queued, then worker picks it up
    from app.workers.publish_tasks import execute_publish_job

    db = get_db_manager().get_async_db()
    fb_page_doc = await db[Collections.SOCIAL_ACCOUNTS].find_one({"_id": ObjectId(fb_id)})
    assert fb_page_doc is not None
    expected_page_id = fb_page_doc["platform_account_id"]

    with patch("app.workers.publish_tasks.execute_publish_job.delay", return_value=None):
        queued_pub = await client.post(
            f"/api/v1/posts/{post_id}/publish",
            headers=headers,
            json={"platforms": ["facebook"], "publish_now": True},
        )
    assert queued_pub.status_code == 202
    job_id = next(
        j["id"] for j in queued_pub.json()["data"]["jobs"] if j["platform"] == "facebook"
    )
    queued_st = (await client.get(f"/api/v1/posts/{post_id}/status", headers=headers)).json()[
        "data"
    ]
    assert queued_st["pending_jobs"] == 1

    # Simulate Celery worker picking up the queued job from queue using Page ID & Page token
    captured_req: dict[str, Any] = {}
    feed_resp = MagicMock()
    feed_resp.status_code = 200
    feed_resp.headers = {"x-fb-trace-id": "fb_trace_feed_1"}
    feed_resp.json.return_value = {"id": f"{expected_page_id}_555111"}

    def _cap_fb_post(self: Any, url: str, **kwargs: Any) -> MagicMock:
        captured_req["url"] = url
        captured_req["data"] = kwargs.get("data", {})
        return feed_resp

    with patch("httpx.Client.post", new=_cap_fb_post):
        worker_res = execute_publish_job.run(job_id)

    assert worker_res["status"] == "published"
    assert worker_res["external_post_id"] == f"{expected_page_id}_555111"
    assert captured_req["url"].endswith(f"/{expected_page_id}/feed")
    assert captured_req["data"]["access_token"] == "tok_fb_page_detail"
    assert "privacy" not in captured_req["data"]

    # Check status, job, attempts, notifications, and IST timezone formatting
    final_st = (await client.get(f"/api/v1/posts/{post_id}/status", headers=headers)).json()["data"]
    assert final_st["post_status"] == PostStatus.PUBLISHED.value
    assert final_st["display_timezone"] == "Asia/Kolkata"
    fb_job = next(j for j in final_st["jobs"] if j["platform"] == "facebook")
    assert fb_job["external_post_id"] == f"{expected_page_id}_555111"
    assert fb_job["external_post_url"] == f"https://www.facebook.com/{expected_page_id}_555111"
    assert fb_job["display_timezone"] == "Asia/Kolkata"
    assert fb_job["display_times"]["completed_at"]["time"].endswith("IST")

    attempts_resp = await client.get(f"/api/v1/jobs/{job_id}/attempts", headers=headers)
    assert attempts_resp.status_code == 200
    att = attempts_resp.json()["data"][0]
    assert att["status"] == PublishJobStatus.PUBLISHED.value
    assert att["external_post_id"] == f"{expected_page_id}_555111"
    assert att["display_timezone"] == "Asia/Kolkata"
    assert att["display_times"]["finished_at"]["time"].endswith("IST")

    # 5. Prevent duplicate publishing on already-PUBLISHED post even without idempotency_key
    dup_no_key = await client.post(
        f"/api/v1/posts/{post_id}/publish",
        headers=headers,
        json={"platforms": ["facebook"], "publish_now": True},
    )
    assert dup_no_key.status_code == 409

