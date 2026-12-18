from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from app.enums.media import MediaType
from app.enums.post import PostStatus
from app.enums.social import AccountType, SocialPlatform
from app.integrations.base import PublishOutcome
from app.integrations.facebook.adapter import FacebookAdapter
from app.integrations.instagram.adapter import InstagramAdapter
from app.integrations.whatsapp.adapter import WhatsAppAdapter
from app.integrations.youtube.adapter import YouTubeAdapter
from httpx import AsyncClient
from tests.integration.test_posts_ai_and_publishing import (
    _seed_connected_account,
)


@pytest.mark.asyncio
async def test_provider_rate_limit_retry_handling(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="retry429@example.com")
    headers = user["headers"]
    acct_id = await _seed_connected_account(
        user_id=user["user"]["id"],
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        username="fb_rl",
    )
    post = (
        await client.post(
            "/api/v1/posts",
            headers=headers,
            json={"description": "Rate limit retry check", "target_account_ids": [acct_id]},
        )
    ).json()["data"]

    attempts = 0

    def _flaky_publish(self: Any, **kwargs: Any) -> PublishOutcome:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return PublishOutcome(
                success=False,
                http_status=429,
                retryable=True,
                retry_after_seconds=0,
                error_code="FACEBOOK_TRANSIENT_ERROR",
                error_message="429 Rate Limited",
            )
        return PublishOutcome(
            success=True,
            external_post_id="fb_recovered_1",
            http_status=200,
        )

    with patch(
        "app.integrations.facebook.adapter.FacebookAdapter.publish_post_sync",
        new=_flaky_publish,
    ):
        pub = await client.post(
            f"/api/v1/posts/{post['id']}/publish",
            headers=headers,
            json={"confirm_publish": True, "expected_version": 1},
        )
        assert pub.status_code == 202

        assert attempts == 1
        mid_status = (
            await client.get(f"/api/v1/posts/{post['id']}/status", headers=headers)
        ).json()["data"]
        assert mid_status["jobs"][0]["status"] == "retrying"

        # Reconcile / worker retry executes attempt 2
        from app.workers.scheduled_tasks import reconcile_outbox_and_stale_jobs

        reconcile_outbox_and_stale_jobs()

    assert attempts == 2
    status_data = (await client.get(f"/api/v1/posts/{post['id']}/status", headers=headers)).json()[
        "data"
    ]
    assert status_data["post_status"] == PostStatus.PUBLISHED.value
    job_id = status_data["jobs"][0]["id"]

    attempts_resp = await client.get(f"/api/v1/publishing/jobs/{job_id}/attempts", headers=headers)
    assert attempts_resp.status_code == 200
    assert len(attempts_resp.json()["data"]) >= 1


@pytest.mark.asyncio
async def test_user_settings_notifications_analytics_duplicate_and_admin_features(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="features@example.com")
    admin = await verified_user_factory(email="superadmin@example.com", role="admin")
    headers = user["headers"]

    # Health endpoints
    assert (await client.get("/health/live")).status_code == 200
    assert (await client.get("/health/ready")).status_code == 200

    # Profile & settings
    prof = await client.patch(
        "/api/v1/users/me",
        headers=headers,
        json={
            "name": "Updated Tester",
            "handle": "@updatedtester",
            "brand_name": "SocialSphere Studio",
            "industry": "Creator Tech",
            "country": "India",
            "city": "Hyderabad",
            "website": "https://socialsphere.example.com",
            "brand_description": "Building cross-platform creator workflows.",
            "phone": "+91 9876543210",
            "avatar_preset": "avatar-astronaut",
            "cover_theme": "cobalt",
        },
    )
    assert prof.status_code == 200
    pdata = prof.json()["data"]
    assert pdata["name"] == "Updated Tester"
    assert pdata["handle"] == "updatedtester"
    assert pdata["brand_name"] == "SocialSphere Studio"
    assert pdata["city"] == "Hyderabad"
    assert pdata["avatar_preset"] == "avatar-astronaut"
    assert pdata["cover_theme"] == "cobalt"

    sett = await client.patch(
        "/api/v1/settings",
        headers=headers,
        json={"timezone": "Asia/Kolkata", "default_ai_tone": "casual"},
    )
    assert sett.status_code == 200
    assert sett.json()["data"]["timezone"] == "Asia/Kolkata"

    # Media folder & search
    folder = await client.post("/api/v1/media/folders", headers=headers, json={"name": "Campaigns"})
    assert folder.status_code == 201
    folders = await client.get("/api/v1/media/folders", headers=headers)
    assert len(folders.json()["data"]) == 1

    # Duplicate post & variant edit & regenerate
    acct_id = await _seed_connected_account(
        user_id=user["user"]["id"],
        platform=SocialPlatform.WHATSAPP,
        account_type=AccountType.WHATSAPP_BUSINESS,
        username="+15550001111",
    )
    post = (
        await client.post(
            "/api/v1/posts",
            headers=headers,
            json={
                "title": "Promo",
                "description": "Original message",
                "target_account_ids": [acct_id],
            },
        )
    ).json()["data"]

    dup = await client.post(f"/api/v1/posts/{post['id']}/duplicate", headers=headers)
    assert dup.status_code == 201
    assert "(Copy)" in dup.json()["data"]["title"]

    variant_id = post["variants"][0]["id"]
    var_edit = await client.patch(
        f"/api/v1/posts/{post['id']}/variants/{variant_id}",
        headers=headers,
        json={"version": 1, "caption": "Edited WhatsApp copy", "recipient_phone": "+15559998888"},
    )
    assert var_edit.status_code == 200
    assert var_edit.json()["data"]["version"] == 2

    # Publish & verify notification + analytics (WhatsApp analytics unsupported -> null metrics)
    with patch(
        "app.integrations.whatsapp.adapter.WhatsAppAdapter.publish_post_sync",
        return_value=PublishOutcome(success=True, external_post_id="wamid.123", http_status=200),
    ):
        pub = await client.post(
            f"/api/v1/posts/{post['id']}/publish",
            headers=headers,
            json={"confirm_publish": True, "expected_version": 2},
        )
        assert pub.status_code == 202

    notifs = await client.get("/api/v1/notifications?unread_only=true", headers=headers)
    assert notifs.status_code == 200
    assert notifs.json()["data"]["unread_count"] >= 1
    nid = notifs.json()["data"]["items"][0]["id"]
    assert (
        await client.patch(f"/api/v1/notifications/{nid}/read", headers=headers)
    ).status_code == 200
    assert (await client.post("/api/v1/notifications/read-all", headers=headers)).status_code == 200

    sync_resp = await client.post(f"/api/v1/analytics/posts/{post['id']}/sync", headers=headers)
    assert sync_resp.status_code == 200
    synced_items = sync_resp.json()["data"]
    assert len(synced_items) == 1
    assert synced_items[0]["supported"] is False
    assert synced_items[0]["likes"] is None

    # Data export & activity history
    assert (await client.get("/api/v1/users/me/activity", headers=headers)).status_code == 200
    export = await client.get("/api/v1/users/me/export", headers=headers)
    assert export.status_code == 200
    assert len(export.json()["data"]["posts"]) >= 2

    # Admin feature flags & user management
    flags = await client.patch(
        "/api/v1/admin/feature-flags",
        headers=admin["headers"],
        json={"flags": {"analytics_sync": False}},
    )
    assert flags.status_code == 200
    assert flags.json()["data"]["analytics_sync"] is False
    assert (
        await client.get("/api/v1/admin/audit-logs", headers=admin["headers"])
    ).status_code == 200
    assert (
        await client.get("/api/v1/admin/jobs/failed", headers=admin["headers"])
    ).status_code == 200


def test_social_adapter_contracts_and_unsupported_operations() -> None:
    # YouTube rejects image/text-only with manual share data
    yt = YouTubeAdapter()
    res_yt = yt.publish_post_sync(
        access_token="tok",
        account={"platform_account_id": "ch_1", "username": "chan"},
        snapshot={"title": "My Video", "caption": "Desc", "hashtags": []},
        uploaded_media=[{"media_type": MediaType.IMAGE, "download_url": "https://r2/img.png"}],
    )
    assert res_yt.success is False
    assert res_yt.error_code == "UNSUPPORTED_OPERATION"
    assert res_yt.manual_share_data is not None

    # WhatsApp rejects missing recipient_phone and provides wa.me manual share link
    wa = WhatsAppAdapter()
    res_wa = wa.publish_post_sync(
        access_token="tok",
        account={"platform_account_id": "pn_1", "username": "+1555"},
        snapshot={"caption": "Hello status"},
        uploaded_media=[],
    )
    assert res_wa.success is False
    assert res_wa.error_code == "UNSUPPORTED_OPERATION"
    assert res_wa.manual_share_data is not None
    assert "wa.me" in res_wa.manual_share_data["whatsapp_share_url"]

    # Instagram rejects text-only
    ig = InstagramAdapter()
    res_ig = ig.publish_post_sync(
        access_token="tok",
        account={"platform_account_id": "ig_1", "username": "ig"},
        snapshot={"caption": "Text only"},
        uploaded_media=[],
    )
    assert res_ig.success is False
    assert res_ig.error_code == "UNSUPPORTED_OPERATION"

    # Facebook Page successful mocked HTTP call
    fb = FacebookAdapter()
    mock_resp = MagicMock(spec=httpx.Response)
    mock_resp.status_code = 200
    mock_resp.headers = {"x-fb-trace-id": "trace_1"}
    mock_resp.json.return_value = {"id": "page1_post99"}
    with patch("httpx.Client.post", return_value=mock_resp):
        res_fb = fb.publish_post_sync(
            access_token="tok",
            account={"platform_account_id": "page1", "username": "mypage"},
            snapshot={"caption": "Hello Page", "hashtags": ["news"]},
            uploaded_media=[],
        )
    assert res_fb.success is True
    assert res_fb.external_post_id == "page1_post99"
