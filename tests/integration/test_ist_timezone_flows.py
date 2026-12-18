import re
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from app.core.database import Collections, get_db_manager
from app.enums.notification import NotificationChannel, NotificationType
from app.enums.post import PostStatus, ScheduledPostStatus
from app.enums.social import AccountType, SocialPlatform
from app.integrations.base import AnalyticsOutcome, PublishOutcome
from app.utils.time import utc_now
from app.workers.scheduled_tasks import process_due_scheduled_posts
from bson import ObjectId
from httpx import AsyncClient
from tests.integration.test_posts_ai_and_publishing import _seed_connected_account

_DDMMYYYY_RE = re.compile(r"^\d{2}/\d{2}/\d{4}$")
_AMPM_IST_RE = re.compile(r"^\d{2}:\d{2} (AM|PM) IST$")
_FULL_IST_RE = re.compile(r"^\d{2}/\d{2}/\d{4}, \d{2}:\d{2} (AM|PM) IST$")


def _assert_ist_display_entry(entry: dict[str, Any]) -> None:
    assert _DDMMYYYY_RE.match(entry["date"]), entry
    assert _AMPM_IST_RE.match(entry["time"]), entry
    assert _FULL_IST_RE.match(entry["datetime"]), entry
    assert entry["timezone"] == "Asia/Kolkata"
    assert entry["iso"].endswith("+05:30")


@pytest.mark.asyncio
async def test_ist_display_across_auth_verification_settings_activity_and_notifications(
    client: AsyncClient,
) -> None:
    # 1. Registration defaults to Asia/Kolkata & returns IST timestamps
    reg = await client.post(
        "/api/v1/auth/register",
        json={
            "name": "IST User",
            "email": "istuser@example.com",
            "password": "StrongPassword123!",
        },
    )
    assert reg.status_code == 201, reg.text
    reg_data = reg.json()["data"]
    user_out = reg_data["user"]
    assert user_out["timezone"] == "Asia/Kolkata"
    assert user_out["display_timezone"] == "Asia/Kolkata"
    _assert_ist_display_entry(user_out["display_times"]["created_at"])
    _assert_ist_display_entry(user_out["display_times"]["last_login_at"])

    # 2. Login timestamp updated and formatted in IST
    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "istuser@example.com", "password": "StrongPassword123!"},
    )
    assert login.status_code == 200
    login_user = login.json()["data"]["user"]
    _assert_ist_display_entry(login_user["display_times"]["last_login_at"])
    headers = {"Authorization": f"Bearer {login.json()['data']['access_token']}"}

    # 3. Default settings use Asia/Kolkata
    sett = await client.get("/api/v1/settings", headers=headers)
    assert sett.status_code == 200
    assert sett.json()["data"]["timezone"] == "Asia/Kolkata"
    _assert_ist_display_entry(sett.json()["data"]["display_times"]["updated_at"])

    # 4. Email verification expiry email & verify-email response return IST format while keeping UTC expiry
    captured: dict[str, str] = {}

    def _cap_email(*, to_email: str, subject: str, html_body: str, text_body: str) -> str:
        captured["html"] = html_body
        captured["token"] = text_body.split("token=")[1].splitlines()[0].strip()
        return "ist-email-task"

    with patch("app.services.email_service.EmailService.enqueue_email", side_effect=_cap_email):
        send_v = await client.post("/api/v1/auth/send-verification", headers=headers)
    assert send_v.status_code == 200
    send_data = send_v.json()["data"]
    assert send_data["display_timezone"] == "Asia/Kolkata"
    assert _DDMMYYYY_RE.match(send_data["expires_date_ist"])
    assert _AMPM_IST_RE.match(send_data["expires_time_ist"])
    assert _FULL_IST_RE.match(send_data["expires_at_ist"])
    assert "IST" in captured["html"]

    ver = await client.post("/api/v1/auth/verify-email", json={"token": captured["token"]})
    assert ver.status_code == 200
    _assert_ist_display_entry(ver.json()["data"]["user"]["display_times"]["verified_at"])

    # 5. Notifications & activity logs return DD/MM/YYYY + 12-hour AM/PM IST
    db = get_db_manager().get_async_db()
    uid = ObjectId(user_out["id"])
    now_utc = utc_now()
    await db[Collections.NOTIFICATIONS].insert_one(
        {
            "user_id": uid,
            "type": NotificationType.PUBLISH_SUCCESS,
            "channel": NotificationChannel.IN_APP,
            "title": "IST Notification",
            "message": "Check IST timestamp",
            "is_read": False,
            "read_at": None,
            "metadata": {},
            "created_at": now_utc,
            "updated_at": now_utc,
        }
    )

    notifs = await client.get("/api/v1/notifications", headers=headers)
    assert notifs.status_code == 200
    _assert_ist_display_entry(notifs.json()["data"]["items"][0]["display_times"]["created_at"])

    activity = await client.get("/api/v1/users/me/activity", headers=headers)
    assert activity.status_code == 200
    _assert_ist_display_entry(activity.json()["data"]["items"][0]["display_times"]["created_at"])


@pytest.mark.asyncio
async def test_ist_post_scheduling_calendar_publishing_dashboard_and_analytics(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="istsched@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]

    acct_id = await _seed_connected_account(
        user_id=uid,
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        username="ist_fb_page",
    )

    # Connection timestamp formatted in IST
    conns = await client.get("/api/v1/connections", headers=headers)
    assert conns.status_code == 200
    _assert_ist_display_entry(conns.json()["data"][0]["display_times"]["created_at"])

    # Create post -> IST created_at
    post_resp = await client.post(
        "/api/v1/posts",
        headers=headers,
        json={"description": "Scheduled at IST midnight", "target_account_ids": [acct_id]},
    )
    assert post_resp.status_code == 201
    post_data = post_resp.json()["data"]
    _assert_ist_display_entry(post_data["display_times"]["created_at"])
    post_id = post_data["id"]

    # Schedule at Indian format DD/MM/YYYY hh:mm AM/PM without explicit timezone (defaults to Asia/Kolkata)
    # 15/01/2030, 12:30 AM IST == 14/01/2030 19:00:00 UTC!
    sched_resp = await client.post(
        f"/api/v1/posts/{post_id}/schedule",
        headers=headers,
        json={
            "scheduled_at": "15/01/2030, 12:30 AM",
            "expected_version": 1,
            "confirm_schedule": True,
        },
    )
    assert sched_resp.status_code == 200, sched_resp.text
    sched_data = sched_resp.json()["data"]
    assert sched_data["user_timezone"] == "Asia/Kolkata"
    assert sched_data["scheduled_date_ist"] == "15/01/2030"
    assert sched_data["scheduled_time_ist"] == "12:30 AM IST"
    assert sched_data["scheduled_at_ist"] == "15/01/2030, 12:30 AM IST"
    assert datetime.fromisoformat(sched_data["scheduled_at_utc"].replace("Z", "+00:00")) == datetime(
        2030, 1, 14, 19, 0, 0, tzinfo=UTC
    )

    # DB stores exact UTC instant
    db = get_db_manager().get_async_db()
    sched_doc = await db[Collections.SCHEDULED_POSTS].find_one({"post_id": ObjectId(post_id)})
    assert sched_doc is not None
    assert sched_doc["scheduled_at_utc"] == datetime(2030, 1, 14, 19, 0, 0, tzinfo=UTC)

    # Calendar IST date filter: 15/01/2030 IST finds it, while 14/01/2030 IST does NOT!
    cal_15 = await client.get(
        "/api/v1/scheduling?start_date=15/01/2030&end_date=15/01/2030", headers=headers
    )
    assert cal_15.status_code == 200
    assert len(cal_15.json()["data"]["items"]) == 1

    cal_14 = await client.get(
        "/api/v1/scheduling?start_date=14/01/2030&end_date=14/01/2030", headers=headers
    )
    assert cal_14.status_code == 200
    assert len(cal_14.json()["data"]["items"]) == 0

    # Simulate reaching the scheduled Indian time (via due UTC timestamp) and trigger worker
    await db[Collections.SCHEDULED_POSTS].update_many(
        {"post_id": ObjectId(post_id)},
        {"$set": {"scheduled_at_utc": utc_now() - timedelta(seconds=15)}},
    )
    with patch(
        "app.integrations.facebook.adapter.FacebookAdapter.publish_post_sync",
        return_value=PublishOutcome(success=True, external_post_id="ist_fb_1", http_status=200),
    ):
        beat_res = process_due_scheduled_posts()
        assert beat_res["triggered"] == 1

    pub_status = (await client.get(f"/api/v1/posts/{post_id}/status", headers=headers)).json()["data"]
    assert pub_status["post_status"] == PostStatus.PUBLISHED.value
    assert sched_data["status"] == ScheduledPostStatus.SCHEDULED.value
    _assert_ist_display_entry(pub_status["jobs"][0]["display_times"]["completed_at"])

    # Sync analytics -> synced_at in IST
    with patch(
        "app.integrations.facebook.adapter.FacebookAdapter.fetch_analytics",
        return_value=AnalyticsOutcome(likes=10, comments=2, shares=1, supported=True),
    ):
        sync_resp = await client.post(f"/api/v1/analytics/posts/{post_id}/sync", headers=headers)
    assert sync_resp.status_code == 200
    _assert_ist_display_entry(sync_resp.json()["data"][0]["display_times"]["synced_at"])

    # Dashboard includes IST timestamps across top-level and nested lists
    dash = await client.get("/api/v1/dashboard", headers=headers)
    assert dash.status_code == 200
    dash_data = dash.json()["data"]
    assert dash_data["display_timezone"] == "Asia/Kolkata"
    assert _FULL_IST_RE.match(dash_data["generated_at_ist"])
    _assert_ist_display_entry(dash_data["account_health"][0]["display_times"]["token_expires_at"])
    _assert_ist_display_entry(
        dash_data["recent_publishing_activity"][0]["display_times"]["created_at"]
    )
    _assert_ist_display_entry(dash_data["recent_notifications"][0]["display_times"]["created_at"])
