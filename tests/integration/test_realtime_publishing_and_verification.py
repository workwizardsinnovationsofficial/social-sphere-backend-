"""Integration tests for real-time publishing lifecycle, YouTube/Instagram/Facebook processing verification,
queue dispatch/recovery, duplicate submission protection, and SSE snapshot streams.
"""

import json
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from app.core.config import Settings
from app.core.database import Collections, get_db_manager, to_object_id
from app.core.encryption import TokenEncryptor
from app.core.redis import get_redis_manager
from app.enums.media import MediaStatus, MediaType
from app.enums.post import PostStatus, PublishJobStatus
from app.enums.social import AccountType, ConnectionStatus, SocialPlatform
from app.integrations.base import PublishOutcome
from app.services.publish_service import PublishService
from app.utils.time import utc_now
from app.workers.publish_tasks import execute_publish_job, verify_publish_job_status
from app.workers.scheduled_tasks import (
    reconcile_outbox_and_stale_jobs,
    verify_processing_publications,
)
from bson import ObjectId
from httpx import AsyncClient


def _mock_resp(
    status_code: int,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    content: bytes = b"",
) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    if payload is not None:
        raw = json.dumps(payload).encode("utf-8")
        resp.content = raw
        resp.text = raw.decode("utf-8")
        resp.json.return_value = payload
    else:
        resp.content = content
        resp.text = content.decode("utf-8", errors="ignore")
        resp.json.return_value = {}
    resp.headers = httpx.Headers(headers or {})
    return resp


async def _seed_account(
    *,
    user_id: str,
    platform: SocialPlatform,
    account_type: AccountType,
    username: str,
    platform_account_id: str,
    token: str = "tok_test_1",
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
            "display_name": username,
            "profile_image_url": f"https://cdn.example.com/{username}.jpg",
            "status": ConnectionStatus.CONNECTED.value,
            "capabilities": {"can_publish": True, "can_manage_comments": True},
            "scopes": [
                "youtube.upload",
                "youtube.readonly",
                "pages_manage_posts",
                "instagram_basic",
                "instagram_content_publish",
            ],
            "token_expires_at": now + timedelta(days=30),
            "last_validated_at": now,
            "created_at": now,
            "updated_at": now,
        }
    )
    enc = TokenEncryptor()
    await db[Collections.OAUTH_CONNECTIONS].insert_one(
        {
            "user_id": uid,
            "social_account_id": acct_res.inserted_id,
            "platform": platform.value,
            "access_token_encrypted": enc.encrypt(token),
            "refresh_token_encrypted": None,
            "token_expires_at": now + timedelta(days=30),
            "scopes": ["youtube.upload", "youtube.readonly"],
            "revoked_at": None,
            "created_at": now,
            "updated_at": now,
        }
    )
    return str(acct_res.inserted_id)


async def _seed_video_media(user_id: str, size_bytes: int = 2048) -> str:
    db = get_db_manager().get_async_db()
    now = utc_now()
    uid = to_object_id(user_id)
    res = await db[Collections.MEDIA].insert_one(
        {
            "user_id": uid,
            "filename": "clip.mp4",
            "object_key": f"users/{uid}/media/clip.mp4",
            "thumbnail_key": f"users/{uid}/thumbnails/clip.jpg",
            "media_type": MediaType.VIDEO.value,
            "mime_type": "video/mp4",
            "file_size_bytes": size_bytes,
            "width": 1080,
            "height": 1920,
            "duration_seconds": 15.0,
            "status": MediaStatus.READY.value,
            "created_at": now,
            "updated_at": now,
        }
    )
    return str(res.inserted_id)


@pytest.mark.asyncio
async def test_youtube_video_stays_processing_until_confirmed_and_never_reuploads(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user_bundle = await verified_user_factory(email="ytproc@example.com")
    headers = user_bundle["headers"]
    uid = user_bundle["user"]["id"]
    yt_acct = await _seed_account(
        user_id=uid,
        platform=SocialPlatform.YOUTUBE,
        account_type=AccountType.YOUTUBE_CHANNEL,
        username="yt_channel_1",
        platform_account_id="UC_TEST_1",
    )
    media_id = await _seed_video_media(uid)

    create_res = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "title": "My Video",
            "description": "YouTube test",
            "media_ids": [media_id],
            "target_account_ids": [yt_acct],
            "platform_configs": {
                "youtube": {
                    "content_type": "video",
                    "title": "My Video",
                    "caption": "YouTube test",
                    "privacy_status": "public",
                    "made_for_kids": False,
                    "media_ids": [media_id],
                }
            },
        },
    )
    assert create_res.status_code == 201, create_res.text
    post_doc = create_res.json()["data"]
    post_id = post_doc["id"]

    upload_puts: list[str] = []
    youtube_phase = {"state": "processing"}

    def _mock_post(self: Any, url: str, **kwargs: Any) -> MagicMock:
        return _mock_resp(200, headers={"Location": "https://upload.youtube.test/resumable1"})

    def _mock_get(self: Any, url: str, **kwargs: Any) -> MagicMock:
        if "googleapis.com/youtube/v3/videos" in url:
            if youtube_phase["state"] == "processing":
                return _mock_resp(
                    200,
                    {
                        "items": [
                            {
                                "id": "yt_vid_999",
                                "status": {"uploadStatus": "uploaded", "privacyStatus": "public"},
                                "processingDetails": {"processingStatus": "processing"},
                            }
                        ]
                    },
                )
            return _mock_resp(
                200,
                {
                    "items": [
                        {
                            "id": "yt_vid_999",
                            "status": {"uploadStatus": "processed", "privacyStatus": "public"},
                            "processingDetails": {"processingStatus": "succeeded"},
                        }
                    ]
                },
            )
        return _mock_resp(200, content=b"fake-video-data")

    def _mock_put(self: Any, url: str, **kwargs: Any) -> MagicMock:
        upload_puts.append(url)
        return _mock_resp(200, {"id": "yt_vid_999"})

    with (
        patch(
            "app.services.storage_service.R2StorageService.create_presigned_get_url_sync",
            return_value="https://cdn.example.com/clip.mp4",
        ),
        patch("httpx.Client.post", new=_mock_post),
        patch("httpx.Client.get", new=_mock_get),
        patch("httpx.Client.put", new=_mock_put),
        patch("app.workers.publish_tasks.execute_publish_job.delay") as mock_delay,
    ):
        mock_delay.side_effect = lambda jid: execute_publish_job.run(jid)
        pub_res = await client.post(
            f"/api/v1/posts/{post_id}/publish",
            headers=headers,
            json={
                "confirm_publish": True,
                "expected_version": post_doc["version"],
                "account_ids": [yt_acct],
                "idempotency_key": "idem_yt_proc_001",
            },
        )
        assert pub_res.status_code == 202, pub_res.text
        job_id = pub_res.json()["data"]["jobs"][0]["id"]

        # Duplicate Publish Now with same idempotency_key returns existing operation without re-uploading
        dup_same = await client.post(
            f"/api/v1/posts/{post_id}/publish",
            headers=headers,
            json={
                "confirm_publish": True,
                "expected_version": post_doc["version"],
                "account_ids": [yt_acct],
                "idempotency_key": "idem_yt_proc_001",
            },
        )
        assert dup_same.status_code == 202
        assert len(dup_same.json()["data"]["jobs"]) == 1
        assert len(upload_puts) == 1

        # Second click with NEW idempotency key while publishing -> 409 Conflict
        dup_new = await client.post(
            f"/api/v1/posts/{post_id}/publish",
            headers=headers,
            json={
                "confirm_publish": True,
                "expected_version": post_doc["version"],
                "account_ids": [yt_acct],
                "idempotency_key": "idem_yt_proc_002",
            },
        )
        assert dup_new.status_code == 409

        # Job MUST still be PROCESSING (NOT Published!) with the exact YouTube message
        st_mid = await client.get(f"/api/v1/posts/{post_id}/status", headers=headers)
        assert st_mid.status_code == 200
        mid_data = st_mid.json()["data"]
        assert mid_data["post_status"] == PostStatus.PUBLISHING.value
        assert mid_data["processing_jobs"] == 1
        assert mid_data["jobs"][0]["status"] == PublishJobStatus.PROCESSING.value
        assert mid_data["jobs"][0]["external_post_id"] == "yt_vid_999"
        assert mid_data["jobs"][0]["status_message"] == "Video uploaded successfully. YouTube is processing your video."
        assert mid_data["jobs"][0]["upload_completed_at"] is not None
        assert mid_data["jobs"][0]["published_at"] is None

        # Switch mock YouTube response to processed+succeeded+public and run verification
        youtube_phase["state"] = "processed"
        verify_out = verify_publish_job_status.run(job_id)
        assert verify_out["status"] == "published"
        # Ensure PUT resumable upload was NEVER called a second time
        assert len(upload_puts) == 1

        st_final = await client.get(f"/api/v1/posts/{post_id}/status", headers=headers)
        final_data = st_final.json()["data"]
        assert final_data["post_status"] == PostStatus.PUBLISHED.value
        assert final_data["completed_jobs"] == 1
        assert final_data["processing_jobs"] == 0
        assert final_data["jobs"][0]["status"] == PublishJobStatus.PUBLISHED.value
        assert final_data["jobs"][0]["provider_visibility_status"] == "public"
        assert final_data["jobs"][0]["status_message"] == "Video published successfully on YouTube."
        assert final_data["jobs"][0]["published_at"] is not None

        # Verify SSE snapshot returns the completed status cleanly
        sse_res = await client.get(f"/api/v1/publishing/posts/{post_id}/events?once=true", headers=headers)
        assert sse_res.status_code == 200
        assert "event: snapshot" in sse_res.text
        assert "Video published successfully on YouTube." in sse_res.text


@pytest.mark.asyncio
async def test_youtube_rejection_and_instagram_async_container_verification(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user_bundle = await verified_user_factory(email="ig_yt_verify@example.com")
    headers = user_bundle["headers"]
    uid = user_bundle["user"]["id"]
    yt_acct = await _seed_account(
        user_id=uid,
        platform=SocialPlatform.YOUTUBE,
        account_type=AccountType.YOUTUBE_CHANNEL,
        username="yt_rej_1",
        platform_account_id="UC_REJ_1",
    )
    ig_acct = await _seed_account(
        user_id=uid,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        username="ig_async_1",
        platform_account_id="IG_ASYNC_1",
    )
    media_id = await _seed_video_media(uid)

    create_res = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={
            "title": "Dual Video",
            "description": "Multi platform async",
            "media_ids": [media_id],
            "target_account_ids": [yt_acct, ig_acct],
            "platform_configs": {
                "youtube": {"content_type": "shorts", "title": "Short", "privacy_status": "public", "made_for_kids": False, "media_ids": [media_id]},
                "instagram": {"content_type": "reel", "caption": "Reel", "media_ids": [media_id]},
            },
        },
    )
    assert create_res.status_code == 201, create_res.text
    post_doc = create_res.json()["data"]
    post_id = post_doc["id"]

    ig_phase = {"ready": False, "published_calls": 0}

    def _mock_post(self: Any, url: str, **kwargs: Any) -> MagicMock:
        if "upload/youtube" in url:
            return _mock_resp(200, headers={"Location": "https://upload.youtube.test/rej1"})
        if url.endswith("/media"):
            return _mock_resp(200, {"id": "cont_async_1"})
        if url.endswith("/media_publish"):
            ig_phase["published_calls"] += 1
            return _mock_resp(200, {"id": "ig_reel_published_1"})
        return _mock_resp(200, {})

    def _mock_get(self: Any, url: str, **kwargs: Any) -> MagicMock:
        if "googleapis.com/youtube/v3/videos" in url:
            return _mock_resp(
                200,
                {
                    "items": [
                        {
                            "id": "yt_rej_vid_1",
                            "status": {
                                "uploadStatus": "rejected",
                                "privacyStatus": "private",
                                "rejectionReason": "duplicate_content",
                            },
                            "processingDetails": {"processingStatus": "failed"},
                        }
                    ]
                },
            )
        if "cont_async_1" in url:
            return _mock_resp(
                200,
                {"status_code": "FINISHED" if ig_phase["ready"] else "IN_PROGRESS"},
            )
        if "ig_reel_published_1" in url:
            return _mock_resp(200, {"id": "ig_reel_published_1", "permalink": "https://instagram.com/reel/ABC/"})
        return _mock_resp(200, content=b"video-bytes")

    def _mock_put(self: Any, url: str, **kwargs: Any) -> MagicMock:
        return _mock_resp(200, {"id": "yt_rej_vid_1"})

    with (
        patch(
            "app.services.storage_service.R2StorageService.create_presigned_get_url_sync",
            return_value="https://cdn.example.com/clip.mp4",
        ),
        patch("time.sleep", return_value=None),
        patch("httpx.Client.post", new=_mock_post),
        patch("httpx.Client.get", new=_mock_get),
        patch("httpx.Client.put", new=_mock_put),
        patch("app.workers.publish_tasks.execute_publish_job.delay") as mock_delay,
    ):
        mock_delay.side_effect = lambda jid: execute_publish_job.run(jid)
        pub_res = await client.post(
            f"/api/v1/posts/{post_id}/publish",
            headers=headers,
            json={
                "confirm_publish": True,
                "expected_version": post_doc["version"],
                "account_ids": [yt_acct, ig_acct],
            },
        )
        assert pub_res.status_code == 202, pub_res.text
        jobs = pub_res.json()["data"]["jobs"]
        ig_job = next(j for j in jobs if j["platform"] == "instagram")
        yt_job = next(j for j in jobs if j["platform"] == "youtube")

        st_after_init = await client.get(f"/api/v1/posts/{post_id}/status", headers=headers)
        by_id = {j["id"]: j for j in st_after_init.json()["data"]["jobs"]}
        assert by_id[yt_job["id"]]["status"] == PublishJobStatus.FAILED.value
        assert by_id[yt_job["id"]]["error_code"] == "YOUTUBE_UPLOAD_REJECTED"
        assert "duplicate_content" in (by_id[yt_job["id"]]["error_message"] or "")
        # IG container stayed IN_PROGRESS -> handed off cleanly to PROCESSING with creation_id saved
        assert by_id[ig_job["id"]]["status"] == PublishJobStatus.PROCESSING.value
        assert by_id[ig_job["id"]]["creation_id"] == "cont_async_1"

        # Now Instagram container finishes -> verify_publish_job_status calls media_publish ONCE
        ig_phase["ready"] = True
        verify_ig = verify_publish_job_status.run(ig_job["id"])
        assert verify_ig["status"] == "published"
        assert ig_phase["published_calls"] == 1

        st_final = await client.get(f"/api/v1/posts/{post_id}/status", headers=headers)
        assert st_final.json()["data"]["post_status"] == PostStatus.PARTIALLY_PUBLISHED.value


@pytest.mark.asyncio
async def test_worker_restart_recovery_and_dev_fallback_exception_safety(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user_bundle = await verified_user_factory(email="recover@example.com")
    uid = user_bundle["user"]["id"]
    acct_id = await _seed_account(
        user_id=uid,
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        username="fb_page_1",
        platform_account_id="FB_PAGE_1",
    )
    acct_id_2 = await _seed_account(
        user_id=uid,
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        username="fb_page_2",
        platform_account_id="FB_PAGE_2",
    )

    db = get_db_manager().get_async_db()
    now = utc_now()
    post_oid = ObjectId()
    var_oid = ObjectId()
    op_id = "op_recover_1"
    await db[Collections.POSTS].insert_one(
        {
            "_id": post_oid,
            "user_id": to_object_id(uid),
            "title": "Recover Test",
            "description": "Crash recovery",
            "status": PostStatus.PUBLISHING.value,
            "latest_operation_id": op_id,
            "created_at": now,
            "updated_at": now,
        }
    )

    # 1. Orphaned QUEUED job (> 30s old, lease=None)
    queued_oid = ObjectId()
    await db[Collections.PUBLISH_JOBS].insert_one(
        {
            "_id": queued_oid,
            "user_id": to_object_id(uid),
            "post_id": post_oid,
            "variant_id": var_oid,
            "social_account_id": to_object_id(acct_id),
            "platform": SocialPlatform.FACEBOOK.value,
            "operation_id": op_id,
            "idempotency_key": f"{op_id}:q",
            "snapshot": {"caption": "Recover me"},
            "status": PublishJobStatus.QUEUED.value,
            "attempt_count": 0,
            "max_attempts": 3,
            "lease_expires_at": None,
            "created_at": now - timedelta(seconds=60),
            "updated_at": now - timedelta(seconds=60),
        }
    )

    # 2. Due PROCESSING job that already has external_post_id (must verify, NOT re-upload)
    proc_oid = ObjectId()
    await db[Collections.PUBLISH_JOBS].insert_one(
        {
            "_id": proc_oid,
            "user_id": to_object_id(uid),
            "post_id": post_oid,
            "variant_id": ObjectId(),
            "social_account_id": to_object_id(acct_id_2),
            "platform": SocialPlatform.FACEBOOK.value,
            "operation_id": op_id,
            "idempotency_key": f"{op_id}:p",
            "snapshot": {"caption": "Verify me", "content_type": "video"},
            "status": PublishJobStatus.PROCESSING.value,
            "external_post_id": "fb_vid_saved_1",
            "attempt_count": 1,
            "verify_attempts": 1,
            "next_verify_at": now - timedelta(seconds=10),
            "lease_expires_at": None,
            "created_at": now - timedelta(seconds=60),
            "updated_at": now - timedelta(seconds=60),
        }
    )

    verify_called_with: list[str] = []
    publish_called_with: list[str] = []

    def _fake_verify(self: Any, **kwargs: Any) -> PublishOutcome:
        verify_called_with.append(str(kwargs.get("external_post_id")))
        return PublishOutcome(
            success=True,
            processing_pending=False,
            external_post_id=kwargs.get("external_post_id"),
            external_post_url="https://facebook.com/fb_vid_saved_1",
            status_message="Published successfully on Facebook Page.",
        )

    def _fake_publish(self: Any, **kwargs: Any) -> PublishOutcome:
        publish_called_with.append(str(kwargs["snapshot"].get("caption")))
        return PublishOutcome(
            success=True,
            external_post_id="fb_post_recovered_1",
            external_post_url="https://facebook.com/fb_post_recovered_1",
        )

    with (
        patch("app.integrations.facebook.adapter.FacebookAdapter.verify_publish_status_sync", new=_fake_verify),
        patch("app.integrations.facebook.adapter.FacebookAdapter.publish_post_sync", new=_fake_publish),
        patch("app.workers.publish_tasks.execute_publish_job.delay", side_effect=lambda jid: execute_publish_job.run(jid)),
        patch("app.workers.publish_tasks.verify_publish_job_status.delay", side_effect=lambda jid: verify_publish_job_status.run(jid)),
    ):
        rec_stats = reconcile_outbox_and_stale_jobs()
        ver_stats = verify_processing_publications()

    assert rec_stats["outbox_dispatched"] >= 1
    assert ver_stats["verified_dispatched"] >= 1
    assert "Recover me" in publish_called_with
    assert verify_called_with == ["fb_vid_saved_1"]

    # Also test dev fallback resilience when celery.control.ping raises an exception in dev mode
    dev_settings = Settings(APP_ENV="development", CELERY_TASK_ALWAYS_EAGER=False)
    svc = PublishService(db, get_redis_manager(), dev_settings)
    fallback_oid = ObjectId()
    with (
        patch("app.workers.celery_app.celery_app.control.ping", side_effect=RuntimeError("broker timeout")),
        patch("app.services.publish_service._schedule_dev_publish_thread") as mock_dev_thread,
        patch.object(svc.outbox, "mark_dispatched") as mock_mark_dispatched,
    ):
        await svc._dispatch_outbox_entries([{"_id": ObjectId(), "job_id": fallback_oid}])
    mock_dev_thread.assert_called_once_with(str(fallback_oid))
    mock_mark_dispatched.assert_called_once()
