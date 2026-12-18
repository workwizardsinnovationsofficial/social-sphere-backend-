"""Integration tests for separated publication/analytics statuses, LinkedIn text previews & analytics, individual destination deletion, and external deletion sync."""

import json
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from app.core.config import get_settings
from app.core.database import Collections, get_db_manager, to_object_id
from app.core.encryption import TokenEncryptor
from app.enums.media import MediaStatus, MediaType
from app.enums.post import AnalyticsSyncStatus, PostStatus, PublicationStatus, PublishJobStatus
from app.enums.social import AccountType, ConnectionStatus, SocialPlatform
from app.utils.time import utc_now
from httpx import AsyncClient

_ORIG_ASYNC_GET = AsyncClient.get


def _mock_response(
    status_code: int,
    payload: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    if payload is not None:
        raw = json.dumps(payload).encode("utf-8")
        resp.content = raw
        resp.text = raw.decode("utf-8")
        resp.json.return_value = payload
    else:
        resp.content = b""
        resp.text = ""
        resp.json.return_value = {}
    resp.headers = httpx.Headers(headers or {})
    return resp


async def _seed_connected_account(
    *,
    user_id: str,
    platform: SocialPlatform,
    account_type: AccountType,
    platform_account_id: str,
    username: str,
    display_name: str,
    access_token: str,
    scopes: list[str],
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
            "profile_image_url": "https://cdn.test.local/avatar.jpg",
            "status": ConnectionStatus.CONNECTED.value,
            "scopes": scopes,
            "token_expires_at": now + timedelta(days=30),
            "metadata": {},
            "created_at": now,
            "updated_at": now,
        }
    )
    acct_id = acct_res.inserted_id
    enc = TokenEncryptor(get_settings())
    await db[Collections.OAUTH_CONNECTIONS].insert_one(
        {
            "user_id": uid,
            "social_account_id": acct_id,
            "platform": platform.value,
            "access_token_encrypted": enc.encrypt(access_token),
            "refresh_token_encrypted": None,
            "token_type": "Bearer",
            "token_expires_at": now + timedelta(days=30),
            "revoked_at": None,
            "scopes": scopes,
            "created_at": now,
            "updated_at": now,
        }
    )
    return str(acct_id)


async def _seed_post_and_job(
    *,
    user_id: str,
    account_id: str,
    platform: SocialPlatform,
    account_type: AccountType,
    platform_account_id: str,
    username: str,
    display_name: str,
    external_post_id: str,
    external_post_url: str,
    caption: str,
    post_id_override: Any | None = None,
    media_objects: list[dict[str, Any]] | None = None,
    content_type: str = "text",
    initial_pub_status: str = PublicationStatus.PUBLISHED.value,
) -> tuple[str, str]:
    db = get_db_manager().get_async_db()
    now = utc_now()
    uid = to_object_id(user_id)
    acct_oid = to_object_id(account_id)

    if post_id_override is None:
        post_res = await db[Collections.POSTS].insert_one(
            {
                "user_id": uid,
                "description": caption,
                "status": PostStatus.PUBLISHED.value,
                "selected_account_ids": [acct_oid],
                "media_ids": [to_object_id(m["media_id"]) for m in (media_objects or [])],
                "created_at": now,
                "updated_at": now,
            }
        )
        post_oid = post_res.inserted_id
    else:
        post_oid = post_id_override

    var_res = await db[Collections.POST_VARIANTS].insert_one(
        {
            "post_id": post_oid,
            "user_id": uid,
            "social_account_id": acct_oid,
            "platform": platform.value,
            "caption": caption,
            "post_format": "post",
            "visibility": "PUBLIC",
            "created_at": now,
            "updated_at": now,
        }
    )
    job_res = await db[Collections.PUBLISH_JOBS].insert_one(
        {
            "user_id": uid,
            "post_id": post_oid,
            "variant_id": var_res.inserted_id,
            "operation_id": f"op_{platform.value}_{external_post_id}",
            "social_account_id": acct_oid,
            "platform": platform.value,
            "idempotency_key": f"idem_{platform.value}_{external_post_id}",
            "status": PublishJobStatus.PUBLISHED.value,
            "publication_status": initial_pub_status,
            "content_type": content_type,
            "external_post_id": external_post_id,
            "external_post_url": external_post_url,
            "provider_visibility_status": "PUBLIC",
            "snapshot": {
                "platform": platform.value,
                "account_type": account_type.value,
                "platform_account_id": platform_account_id,
                "username": username,
                "display_name": display_name,
                "caption": caption,
                "post_format": "post",
                "content_type": content_type,
                "visibility": "PUBLIC",
                "media_objects": media_objects or [],
            },
            "published_at": now,
            "completed_at": now,
            "created_at": now,
            "updated_at": now,
        }
    )
    return str(post_oid), str(job_res.inserted_id)


@pytest.mark.asyncio
async def test_linkedin_text_post_remains_published_when_read_and_analytics_restricted(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    owner = await verified_user_factory(email="li_owner@example.com")
    other = await verified_user_factory(email="li_other@example.com")

    li_acct_id = await _seed_connected_account(
        user_id=owner["user"]["id"],
        platform=SocialPlatform.LINKEDIN,
        account_type=AccountType.LINKEDIN_PERSON,
        platform_account_id="urn:li:person:abc123",
        username="boppudi-santhosh",
        display_name="Boppudi Santhosh",
        access_token="li_token_valid_value",
        scopes=["openid", "profile", "w_member_social"],
    )
    _, pub_id = await _seed_post_and_job(
        user_id=owner["user"]["id"],
        account_id=li_acct_id,
        platform=SocialPlatform.LINKEDIN,
        account_type=AccountType.LINKEDIN_PERSON,
        platform_account_id="urn:li:person:abc123",
        username="boppudi-santhosh",
        display_name="Boppudi Santhosh",
        external_post_id="urn:li:share:7539373883821355008",
        external_post_url="https://www.linkedin.com/feed/update/urn:li:share:7539373883821355008/",
        caption="Line one\n\nChecking #SocialSphere https://example.com/post",
        content_type="text",
        # Deliberately seed stale legacy value to verify automatic safe normalization
        initial_pub_status=PublicationStatus.PERMISSION_REQUIRED.value,
    )

    def _fake_sync_get(self: Any, url: str, *args: Any, **kwargs: Any) -> Any:
        return _mock_response(
            403,
            {"status": 403, "code": "ACCESS_DENIED", "message": "Not enough permissions"},
        )

    with patch("httpx.Client.get", new=_fake_sync_get):
        sync_resp = await client.post(
            f"/api/v1/history/{pub_id}/sync-status",
            headers=owner["headers"],
        )
        assert sync_resp.status_code == 200, sync_resp.text
        sync_data = sync_resp.json()["data"]
        assert sync_data["publication_status"] == PublicationStatus.PUBLISHED.value
        assert sync_data["provider_status"] == PublicationStatus.STATUS_UNAVAILABLE.value

        hist_resp = await client.get("/api/v1/history", headers=owner["headers"])
        assert hist_resp.status_code == 200, hist_resp.text
        item = hist_resp.json()["data"]["items"][0]
        assert item["publication_status"] == PublicationStatus.PUBLISHED.value
        assert item["provider_status"] == PublicationStatus.STATUS_UNAVAILABLE.value
        assert item["content_type"] == "text"
        assert item["media_items"] == []
        assert item["visibility"] == "PUBLIC"
        assert "\n\nChecking #SocialSphere" in item["caption"]

        refresh_resp = await client.post(
            f"/api/v1/history/{pub_id}/insights/refresh",
            headers=owner["headers"],
        )
        assert refresh_resp.status_code == 200, refresh_resp.text
        ins = refresh_resp.json()["data"]
        assert ins["publication_status"] == PublicationStatus.PUBLISHED.value
        assert ins["provider_status"] == PublicationStatus.STATUS_UNAVAILABLE.value
        assert ins["analytics_sync_status"] == AnalyticsSyncStatus.PERMISSION_REQUIRED.value
        assert ins["analytics_permission_status"] == "permission_required"
        assert ins["permission_required"] is True
        assert "r_member_postAnalytics" in ins["missing_permissions"]
        assert ins["linkedin_details"]["analytics_supported"] is False
        assert ins["linkedin_details"]["required_scope"] == "r_member_postAnalytics"

    # Cross-user access control must remain isolated
    other_resp = await client.get(f"/api/v1/history/{pub_id}/insights", headers=other["headers"])
    assert other_resp.status_code == 404


@pytest.mark.asyncio
async def test_linkedin_personal_member_analytics_total_and_daily_with_scope(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    owner = await verified_user_factory(email="li_analytics@example.com")
    li_acct_id = await _seed_connected_account(
        user_id=owner["user"]["id"],
        platform=SocialPlatform.LINKEDIN,
        account_type=AccountType.LINKEDIN_PERSON,
        platform_account_id="urn:li:person:mem007",
        username="member-pro",
        display_name="Member Pro",
        access_token="li_analytics_token",
        scopes=["openid", "profile", "w_member_social", "r_member_postAnalytics"],
    )
    _, pub_id = await _seed_post_and_job(
        user_id=owner["user"]["id"],
        account_id=li_acct_id,
        platform=SocialPlatform.LINKEDIN,
        account_type=AccountType.LINKEDIN_PERSON,
        platform_account_id="urn:li:person:mem007",
        username="member-pro",
        display_name="Member Pro",
        external_post_id="urn:li:share:9000111222333",
        external_post_url="https://www.linkedin.com/feed/update/urn:li:share:9000111222333/",
        caption="Official analytics sync test",
        content_type="text",
    )

    total_by_type = {
        "IMPRESSION": 1540,
        "MEMBERS_REACHED": 890,
        "REACTION": 42,
        "COMMENT": 7,
        "RESHARE": 5,
        "LINK_CLICKS": 19,
        "POST_SAVE": 11,
    }

    async def _fake_analytics_async_get(self: Any, url: str, *args: Any, **kwargs: Any) -> Any:
        url_str = str(url)
        if url_str.startswith("/api/") or "testserver" in url_str:
            return await _ORIG_ASYNC_GET(self, url, *args, **kwargs)
        params = kwargs.get("params") or {}
        if "memberCreatorPostAnalytics" in url_str:
            qt = str(params.get("queryType") or "")
            agg = str(params.get("aggregation") or "")
            if agg == "TOTAL":
                val = total_by_type.get(qt, 0)
                return _mock_response(
                    200,
                    {"elements": [{"count": val, "metricType": {"com.linkedin.adsexternalapi.memberanalytics.v1.MetricType": qt}}]},
                )
            if agg == "DAILY":
                return _mock_response(
                    200,
                    {
                        "elements": [
                            {
                                "count": 400 if qt == "IMPRESSION" else 12,
                                "dateRange": {
                                    "start": {"year": 2026, "month": 12, "day": 16},
                                    "end": {"year": 2026, "month": 12, "day": 16},
                                },
                            },
                            {
                                "count": 1140 if qt == "IMPRESSION" else 30,
                                "dateRange": {
                                    "start": {"year": 2026, "month": 12, "day": 17},
                                    "end": {"year": 2026, "month": 12, "day": 17},
                                },
                            },
                        ]
                    },
                )
        return _mock_response(403, {"status": 403, "message": "No read permission"})

    with patch("httpx.AsyncClient.get", new=_fake_analytics_async_get):
        refresh_resp = await client.post(
            f"/api/v1/history/{pub_id}/insights/refresh",
            headers=owner["headers"],
        )
        assert refresh_resp.status_code == 200, refresh_resp.text
        ins = refresh_resp.json()["data"]
        assert ins["publication_status"] == PublicationStatus.PUBLISHED.value
        assert ins["analytics_sync_status"] == AnalyticsSyncStatus.SYNCED.value
        assert ins["analytics_permission_status"] == "granted"
        assert ins["permission_required"] is False
        assert ins["overview"]["impressions"] == 1540
        assert ins["overview"]["accounts_reached"] == 890
        assert ins["overview"]["clicks"] == 19
        assert ins["engagement"]["likes"] == 42
        assert ins["engagement"]["comments"] == 7
        assert ins["engagement"]["shares"] == 5
        assert ins["engagement"]["saves"] == 11
        assert ins["linkedin_details"]["analytics_supported"] is True

        trends_resp = await client.get(
            f"/api/v1/history/{pub_id}/insights/trends",
            headers=owner["headers"],
        )
        assert trends_resp.status_code == 200, trends_resp.text
        trends = trends_resp.json()["data"]
        assert len(trends["points"]) >= 2


@pytest.mark.asyncio
async def test_individual_platform_deletion_isolates_siblings_and_media(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    owner = await verified_user_factory(email="multi_del@example.com")
    other = await verified_user_factory(email="multi_other@example.com")
    db = get_db_manager().get_async_db()
    uid = to_object_id(owner["user"]["id"])
    now = utc_now()

    # Seed shared R2 media document + shared multi-platform post + FB, IG, LI accounts
    media_res = await db[Collections.MEDIA].insert_one(
        {
            "user_id": uid,
            "filename": "shared.jpg",
            "media_type": MediaType.IMAGE.value,
            "mime_type": "image/jpeg",
            "file_size_bytes": 55000,
            "object_key": "users/multi/shared.jpg",
            "storage_key": "users/multi/shared.jpg",
            "public_url": "https://r2.test.local/shared.jpg",
            "status": MediaStatus.READY.value,
            "created_at": now,
            "updated_at": now,
        }
    )
    media_obj = [
        {
            "media_id": str(media_res.inserted_id),
            "media_type": "image",
            "mime_type": "image/jpeg",
            "storage_key": "users/multi/shared.jpg",
            "original_url": "https://r2.test.local/shared.jpg",
        }
    ]
    fb_acct = await _seed_connected_account(
        user_id=owner["user"]["id"],
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        platform_account_id="fb_page_1",
        username="Santhosh41",
        display_name="Santhosh41",
        access_token="fb_tok",
        scopes=["pages_manage_posts", "read_insights"],
    )
    ig_acct = await _seed_connected_account(
        user_id=owner["user"]["id"],
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        platform_account_id="ig_biz_1",
        username="socialsphere",
        display_name="Social Sphere",
        access_token="ig_tok",
        scopes=["instagram_basic", "instagram_manage_insights"],
    )
    li_acct = await _seed_connected_account(
        user_id=owner["user"]["id"],
        platform=SocialPlatform.LINKEDIN,
        account_type=AccountType.LINKEDIN_PERSON,
        platform_account_id="urn:li:person:p1",
        username="boppudi-santhosh",
        display_name="Boppudi Santhosh",
        access_token="li_tok",
        scopes=["w_member_social"],
    )

    post_oid_str, fb_pub_id = await _seed_post_and_job(
        user_id=owner["user"]["id"],
        account_id=fb_acct,
        platform=SocialPlatform.FACEBOOK,
        account_type=AccountType.FACEBOOK_PAGE,
        platform_account_id="fb_page_1",
        username="Santhosh41",
        display_name="Santhosh41",
        external_post_id="fb_page_1_111",
        external_post_url="https://facebook.com/fb_page_1/posts/111",
        caption="Multi-platform campaign post",
        media_objects=media_obj,
        content_type="image",
    )
    post_oid = to_object_id(post_oid_str)
    _, ig_pub_id = await _seed_post_and_job(
        user_id=owner["user"]["id"],
        account_id=ig_acct,
        platform=SocialPlatform.INSTAGRAM,
        account_type=AccountType.INSTAGRAM_BUSINESS,
        platform_account_id="ig_biz_1",
        username="socialsphere",
        display_name="Social Sphere",
        external_post_id="ig_media_222",
        external_post_url="https://instagram.com/p/222",
        caption="Multi-platform campaign post",
        post_id_override=post_oid,
        media_objects=media_obj,
        content_type="image",
    )
    _, li_pub_id = await _seed_post_and_job(
        user_id=owner["user"]["id"],
        account_id=li_acct,
        platform=SocialPlatform.LINKEDIN,
        account_type=AccountType.LINKEDIN_PERSON,
        platform_account_id="urn:li:person:p1",
        username="boppudi-santhosh",
        display_name="Boppudi Santhosh",
        external_post_id="urn:li:share:333",
        external_post_url="https://www.linkedin.com/feed/update/urn:li:share:333/",
        caption="Multi-platform campaign post",
        post_id_override=post_oid,
        content_type="text",
    )

    # 1. Cross-user delete must fail 404
    unauth_del = await client.request(
        "DELETE",
        f"/api/v1/history/{li_pub_id}",
        headers=other["headers"],
        json={"mode": "delete_from_social", "confirm": True},
    )
    assert unauth_del.status_code == 404

    # 2. Failed provider delete must NOT mark destination deleted
    with patch(
        "httpx.Client.delete",
        return_value=_mock_response(500, {"message": "LinkedIn temporary error"}),
    ):
        fail_del = await client.request(
            "DELETE",
            f"/api/v1/history/{li_pub_id}",
            headers=owner["headers"],
            json={"mode": "delete_from_social", "confirm": True},
        )
        assert fail_del.status_code in (400, 422, 502)
        li_job_after_fail = await db[Collections.PUBLISH_JOBS].find_one({"_id": to_object_id(li_pub_id)})
        assert li_job_after_fail is not None
        assert li_job_after_fail["publication_status"] == PublicationStatus.PUBLISHED.value

    # 3. Successful LinkedIn deletion affects ONLY LinkedIn destination; FB, IG, parent post & R2 media untouched
    deleted_urls: list[str] = []

    def _fake_delete_ok(self: Any, url: str, *args: Any, **kwargs: Any) -> Any:
        deleted_urls.append(str(url))
        return _mock_response(204)

    with patch("httpx.Client.delete", new=_fake_delete_ok):
        ok_del = await client.request(
            "DELETE",
            f"/api/v1/history/{li_pub_id}",
            headers=owner["headers"],
            json={"mode": "delete_from_social", "confirm": True},
        )
        assert ok_del.status_code == 200, ok_del.text
        del_payload = ok_del.json()["data"]
        assert del_payload["deleted_from_provider"] is True
        assert del_payload["publication_status"] == PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value

    assert len(deleted_urls) == 1
    assert "api.linkedin.com/rest/posts/" in deleted_urls[0]

    li_job = await db[Collections.PUBLISH_JOBS].find_one({"_id": to_object_id(li_pub_id)})
    fb_job = await db[Collections.PUBLISH_JOBS].find_one({"_id": to_object_id(fb_pub_id)})
    ig_job = await db[Collections.PUBLISH_JOBS].find_one({"_id": to_object_id(ig_pub_id)})
    parent_post = await db[Collections.POSTS].find_one({"_id": post_oid})
    media_doc = await db[Collections.MEDIA].find_one({"_id": media_res.inserted_id})

    assert li_job is not None and li_job["publication_status"] == PublicationStatus.DELETED_THROUGH_SOCIALSPHERE.value
    assert li_job["deletion_source"] == "user"
    assert li_job["deleted_at"] is not None
    assert fb_job is not None and fb_job["publication_status"] == PublicationStatus.PUBLISHED.value
    assert ig_job is not None and ig_job["publication_status"] == PublicationStatus.PUBLISHED.value
    assert parent_post is not None and parent_post["status"] == PostStatus.PUBLISHED.value
    assert media_doc is not None and media_doc["status"] == MediaStatus.READY.value

    # 4. Remove Facebook destination from SocialSphere History only -> Instagram remains visible
    hist_rm = await client.request(
        "DELETE",
        f"/api/v1/history/{fb_pub_id}",
        headers=owner["headers"],
        json={"mode": "remove_from_history", "confirm": True},
    )
    assert hist_rm.status_code == 200, hist_rm.text
    list_after = await client.get("/api/v1/history", headers=owner["headers"])
    remaining_ids = [item["id"] for item in list_after.json()["data"]["items"]]
    assert fb_pub_id not in remaining_ids
    assert ig_pub_id in remaining_ids
    assert li_pub_id in remaining_ids


@pytest.mark.asyncio
async def test_external_deletion_vs_temporary_api_failure(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    owner = await verified_user_factory(email="ext_del@example.com")
    db = get_db_manager().get_async_db()

    li_acct = await _seed_connected_account(
        user_id=owner["user"]["id"],
        platform=SocialPlatform.LINKEDIN,
        account_type=AccountType.LINKEDIN_PERSON,
        platform_account_id="urn:li:person:ext1",
        username="ext-user",
        display_name="Ext User",
        access_token="li_ext_tok",
        scopes=["w_member_social", "r_member_social"],
    )
    _, pub_gone_id = await _seed_post_and_job(
        user_id=owner["user"]["id"],
        account_id=li_acct,
        platform=SocialPlatform.LINKEDIN,
        account_type=AccountType.LINKEDIN_PERSON,
        platform_account_id="urn:li:person:ext1",
        username="ext-user",
        display_name="Ext User",
        external_post_id="urn:li:share:404000",
        external_post_url="https://www.linkedin.com/feed/update/urn:li:share:404000/",
        caption="Externally deleted post",
        content_type="text",
    )
    _, pub_temp_err_id = await _seed_post_and_job(
        user_id=owner["user"]["id"],
        account_id=li_acct,
        platform=SocialPlatform.LINKEDIN,
        account_type=AccountType.LINKEDIN_PERSON,
        platform_account_id="urn:li:person:ext1",
        username="ext-user",
        display_name="Ext User",
        external_post_id="urn:li:share:503000",
        external_post_url="https://www.linkedin.com/feed/update/urn:li:share:503000/",
        caption="Temporary provider outage post",
        content_type="text",
    )

    with patch("httpx.Client.get", return_value=_mock_response(404, {"message": "Not found"})):
        r_gone = await client.post(
            f"/api/v1/history/{pub_gone_id}/sync-status",
            headers=owner["headers"],
        )
        assert r_gone.status_code == 200, r_gone.text
        d_gone = r_gone.json()["data"]
        assert d_gone["publication_status"] == PublicationStatus.DELETED_EXTERNALLY.value
        assert d_gone["deletion_source"] == "external"
        assert d_gone["deleted_at"] is not None

    with patch("httpx.Client.get", return_value=_mock_response(503, {"message": "Service unavailable"})):
        r_err = await client.post(
            f"/api/v1/history/{pub_temp_err_id}/sync-status",
            headers=owner["headers"],
        )
        assert r_err.status_code == 200, r_err.text
        d_err = r_err.json()["data"]
        assert d_err["publication_status"] != PublicationStatus.DELETED_EXTERNALLY.value

    job_err = await db[Collections.PUBLISH_JOBS].find_one({"_id": to_object_id(pub_temp_err_id)})
    assert job_err is not None
    assert job_err.get("deleted_at") is None
