from typing import Any

import httpx
from fastapi import APIRouter, Depends, Query, Request
from pydantic import Field
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, get_settings
from app.core.constants import ErrorCode
from app.core.exceptions import (
    ExternalProviderException,
    ForbiddenException,
    NotFoundException,
    ValidationException,
)
from app.core.logging import get_logger
from app.core.permissions import assert_resource_owner
from app.core.redis import RedisManager
from app.dependencies import (
    get_db,
    get_redis,
    require_admin,
    require_authenticated_user,
    require_verified_user,
)
from app.enums.social import ConnectionStatus, SocialPlatform
from app.integrations.meta_common import parse_meta_graph_error
from app.integrations.registry import get_social_adapter
from app.integrations.telegram.adapter import TelegramAdapter
from app.integrations.whatsapp.adapter import WhatsAppAdapter
from app.repositories.social_repository import SocialAccountRepository
from app.schemas.common import StrictRequestSchema, ok_response
from app.services.oauth_service import OAuthConnectionService
from app.services.storage_service import R2StorageService
from app.services.token_service import TokenService

logger = get_logger(__name__)
router = APIRouter(prefix="/integrations", tags=["Integration Diagnostics"])

_ALL_HEALTH_PLATFORMS = (
    "google",
    "facebook",
    "instagram",
    "youtube",
    "x",
    "pinterest",
    "telegram",
    "whatsapp",
    "linkedin",
)


class DiagnosticTestPublishRequest(StrictRequestSchema):
    dry_run: bool = Field(
        default=True,
        description="When true, validates config and variant payload without sending any external request.",
    )
    confirm_external_send: bool = Field(
        default=False,
        description="Must be true to execute a real test publish when dry_run is false.",
    )
    account_id: str | None = Field(
        default=None,
        min_length=12,
        max_length=64,
        description="Connected social_account ID owned by the admin user to test against.",
    )
    caption: str = Field(
        default=(
            "SocialSphere API Integration Test\n\n"
            "Testing secure multi-platform publishing through the SocialSphere backend."
        ),
        min_length=1,
        max_length=2000,
    )
    recipient_phone: str | None = Field(default=None, max_length=32)
    template_name: str | None = Field(default=None, max_length=128)


async def _build_platform_health(
    platform_key: str,
    *,
    settings: Settings,
    live: bool,
    oauth_service: OAuthConnectionService,
) -> dict[str, Any]:
    plat = platform_key.lower().strip()
    if plat == "google":
        ok, reason = settings.validate_google_oauth_config()
        return {
            "platform": "google",
            "configured": ok,
            "availability_status": "configured" if ok else "unconfigured",
            "redirect_uri": settings.GOOGLE_REDIRECT_URI,
            "reason": reason,
            "live_probe": {"supported": False} if live else None,
        }

    try:
        enum_plat = SocialPlatform(plat)
    except ValueError as exc:
        raise NotFoundException(message=f"Unknown integration platform '{platform_key}'.") from exc

    configured, reason = settings.validate_platform_config(enum_plat.value)
    availability = oauth_service._availability_status(enum_plat, configured)
    info: dict[str, Any] = {
        "platform": enum_plat.value,
        "configured": configured,
        "availability_status": availability,
        "redirect_uri": (
            None
            if enum_plat == SocialPlatform.TELEGRAM
            else oauth_service._get_callback_url(enum_plat)
        ),
        "reason": reason,
    }
    if live:
        if not configured:
            info["live_probe"] = {"supported": False, "reason": reason or "Unconfigured"}
        elif enum_plat == SocialPlatform.TELEGRAM:
            tg = TelegramAdapter(settings)
            try:
                bot = await tg.get_me()
                info["live_probe"] = {
                    "ok": True,
                    "bot_id": bot.get("id"),
                    "bot_username": bot.get("username"),
                }
            except Exception as exc:
                info["live_probe"] = {"ok": False, "error": tg._sanitize_error(str(exc))}
        elif enum_plat == SocialPlatform.WHATSAPP:
            wa = WhatsAppAdapter(settings)
            if settings.whatsapp_cloud_api_configured:
                ok_wa, details = await wa.validate_cloud_api()
                info["live_probe"] = {"ok": ok_wa, "details": details}
            else:
                info["live_probe"] = {"supported": False, "reason": "Cloud API test token unset."}
        else:
            info["live_probe"] = {
                "supported": False,
                "reason": "Requires user OAuth consent token; validate a connected account via POST /connections/{platform}/test.",
            }
    return info


@router.get(
    "/health",
    summary="Check configuration and readiness of all platform integrations",
)
async def integrations_health(
    request: Request,
    live: bool = Query(
        default=False,
        description="Run non-destructive read-only provider probes (Telegram getMe, WhatsApp phone check).",
    ),
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    mongo_ok = False
    redis_ok = False
    try:
        await db.command("ping")
        mongo_ok = True
    except Exception:
        mongo_ok = False
    try:
        await redis_mgr.ping_async()
        redis_ok = True
    except Exception:
        redis_ok = False

    oauth_service = OAuthConnectionService(db, redis_mgr, settings)
    platforms: dict[str, Any] = {}
    for plat_key in _ALL_HEALTH_PLATFORMS:
        platforms[plat_key] = await _build_platform_health(
            plat_key,
            settings=settings,
            live=live,
            oauth_service=oauth_service,
        )

    return ok_response(
        {
            "database": {"mongodb": mongo_ok},
            "cache_and_broker": {"redis": redis_ok},
            "timezone": settings.DEFAULT_TIMEZONE,
            "integrations": platforms,
        },
        message="Integration health retrieved.",
        request=request,
    )


@router.get(
    "/r2/health",
    summary="Check Cloudflare R2 configuration and optional bucket connectivity",
)
async def r2_storage_health(
    request: Request,
    live: bool = Query(default=False, description="Run live head_bucket and bucket CORS check."),
    user: dict[str, Any] = Depends(require_authenticated_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    from urllib.parse import urlparse

    storage = R2StorageService(settings)
    endpoint_host = urlparse(settings.R2_ENDPOINT_URL or "").hostname
    payload: dict[str, Any] = {
        "configured": storage.is_configured(),
        "bucket": settings.R2_BUCKET if storage.is_configured() else None,
        "endpoint_host": endpoint_host,
    }
    if live:
        if not storage.is_configured():
            raise ExternalProviderException(
                message="Cloudflare R2 storage is not configured.",
                code=ErrorCode.PROVIDER_UNCONFIGURED,
                status_code=503,
            )
        payload["bucket_probe"] = await storage.head_bucket()
        payload["cors"] = await storage.get_bucket_cors()
    return ok_response(payload, message="Cloudflare R2 health retrieved.", request=request)


@router.post(
    "/r2/diagnostic",
    summary="Development-only admin diagnostic test for Cloudflare R2 presigned upload/download",
    description=(
        "Non-production admin endpoint that tests head_bucket, presigned PUT upload of a small sample PNG, "
        "HeadObject size/content-type verification, presigned GET download, and temporary probe deletion."
    ),
)
async def r2_storage_diagnostic(
    request: Request,
    admin_user: dict[str, Any] = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    if settings.is_production:
        raise ForbiddenException(message="R2 diagnostic write test is disabled in production.")
    storage = R2StorageService(settings)
    report = await storage.run_diagnostic_roundtrip()
    return ok_response(report, message="Cloudflare R2 diagnostic roundtrip passed.", request=request)


@router.get(
    "/instagram/locations/search",
    summary="Search Meta Facebook Place location IDs for Instagram geotagging",
)
async def search_instagram_locations(
    request: Request,
    q: str = Query(min_length=2, max_length=120),
    account_id: str | None = Query(default=None, max_length=64),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    accounts_repo = SocialAccountRepository(db)
    target_account: dict[str, Any] | None = None
    if account_id:
        acc = await accounts_repo.find_owned_by_id(account_id, user["_id"])
        target_account = assert_resource_owner(
            acc, user["_id"], not_found_message="Connected account not found."
        )
        if target_account.get("platform") != SocialPlatform.INSTAGRAM.value:
            raise ValidationException(message="Selected account is not an Instagram account.")
    else:
        ig_accounts = await accounts_repo.list_for_user(
            user["_id"],
            platform=SocialPlatform.INSTAGRAM,
            status=ConnectionStatus.CONNECTED,
        )
        target_account = ig_accounts[0] if ig_accounts else None

    if target_account is None:
        return ok_response(
            {
                "supported": False,
                "reason": "Connect an Instagram Business or Creator account to search Meta locations.",
                "items": [],
            },
            message="Instagram location search requires a connected account.",
            request=request,
        )

    token_service = TokenService(redis_mgr=redis_mgr, settings=settings)
    try:
        access_token = await token_service.get_valid_access_token_async(
            db, user_id=user["_id"], account=target_account
        )
    except Exception as exc:
        return ok_response(
            {
                "supported": False,
                "reason": f"Connected Instagram access token unavailable ({exc}). Reconnect account.",
                "items": [],
            },
            message="Instagram location search unavailable.",
            request=request,
        )

    token_candidates: list[str] = [access_token]
    fb_accounts = await accounts_repo.list_for_user(
        user["_id"],
        platform=SocialPlatform.FACEBOOK,
        status=ConnectionStatus.CONNECTED,
    )
    for fb_acct in fb_accounts[:2]:
        try:
            fb_tok = await token_service.get_valid_access_token_async(
                db, user_id=user["_id"], account=fb_acct
            )
            if fb_tok and fb_tok not in token_candidates:
                token_candidates.append(fb_tok)
        except Exception as exc:
            logger.debug("facebook_location_fallback_token_unavailable", error=str(exc))

    if settings.FACEBOOK_APP_ID and settings.FACEBOOK_APP_SECRET:
        fb_app_tok = f"{settings.FACEBOOK_APP_ID}|{settings.FACEBOOK_APP_SECRET}"
        if fb_app_tok not in token_candidates:
            token_candidates.append(fb_app_tok)

    url = f"https://graph.facebook.com/{settings.META_GRAPH_VERSION}/pages/search"
    resp: httpx.Response | None = None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            for candidate_token in token_candidates:
                resp = await client.get(
                    url,
                    params={
                        "q": q.strip(),
                        "fields": "id,name,location,link,category",
                        "limit": 15,
                        "access_token": candidate_token,
                    },
                )
                if resp.status_code < 400:
                    break
    except httpx.RequestError as exc:
        return ok_response(
            {
                "supported": False,
                "reason": f"Network error contacting Meta Graph Pages Search: {exc}",
                "items": [],
            },
            message="Meta location search temporarily unreachable.",
            request=request,
        )

    assert resp is not None
    if resp.status_code >= 400:
        graph_code, _, _, err_msg = parse_meta_graph_error(resp)
        err_lower = err_msg.lower()
        is_auth_or_review_err = (
            graph_code in (1, 10, 100, 190, 200, 283)
            or "authorization" in err_lower
            or "permission" in err_lower
            or "metadata access" in err_lower
        )
        if is_auth_or_review_err:
            reason = (
                "Meta live location search requires Meta App Review 'Page Public Metadata Access'. "
                "You can still save a location label for preview or attach a verified numeric Facebook Place ID."
            )
        else:
            reason = f"Meta location search unavailable ({err_msg})."
        return ok_response(
            {
                "supported": False,
                "reason": reason,
                "graph_code": graph_code,
                "items": [],
            },
            message="Instagram location search unavailable for current app permissions.",
            request=request,
        )

    raw_items = resp.json().get("data", []) if resp.content else []
    items = []
    for entry in raw_items:
        loc = entry.get("location") or {}
        address_parts = [loc.get("street"), loc.get("city"), loc.get("state"), loc.get("country")]
        formatted_addr = ", ".join(str(p).strip() for p in address_parts if p)
        items.append(
            {
                "id": str(entry.get("id") or ""),
                "name": str(entry.get("name") or ""),
                "category": entry.get("category"),
                "city": loc.get("city"),
                "country": loc.get("country"),
                "address": formatted_addr or None,
            }
        )
    return ok_response(
        {"supported": True, "reason": None, "items": [i for i in items if i["id"] and i["name"]]},
        message="Instagram locations retrieved.",
        request=request,
    )


@router.get(
    "/{platform}/health",
    summary="Check configuration and optional live probe for one platform",
)
async def platform_integration_health(
    platform: str,
    request: Request,
    live: bool = Query(default=False),
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    oauth_service = OAuthConnectionService(db, redis_mgr, settings)
    detail = await _build_platform_health(
        platform,
        settings=settings,
        live=live,
        oauth_service=oauth_service,
    )
    return ok_response(detail, message=f"{platform} integration health retrieved.", request=request)


@router.post(
    "/{platform}/test-publish",
    summary="Admin-only diagnostic publish validation or explicit test send",
    description=(
        "Restricted to verified admins. Defaults to dry_run=true; external publishing requires "
        "confirm_external_send=true and an admin-owned connected account_id."
    ),
)
async def test_platform_publish(
    platform: SocialPlatform,
    payload: DiagnosticTestPublishRequest,
    request: Request,
    admin_user: dict[str, Any] = Depends(require_admin),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    ok_cfg, reason = settings.validate_platform_config(platform.value)
    if not ok_cfg:
        raise ExternalProviderException(
            message=reason or f"{platform.value} is not configured.",
            code=ErrorCode.PROVIDER_UNCONFIGURED,
            status_code=503,
        )

    adapter = get_social_adapter(platform, settings=settings)
    if not payload.dry_run and not payload.confirm_external_send:
        raise ValidationException(
            message="Set confirm_external_send=true when dry_run=false.",
            code=ErrorCode.CONFIRMATION_REQUIRED,
        )

    accounts_repo = SocialAccountRepository(db)
    account: dict[str, Any] | None = None
    if payload.account_id:
        acc = await accounts_repo.find_owned_by_id(payload.account_id, admin_user["_id"])
        account = assert_resource_owner(
            acc, admin_user["_id"], not_found_message="Connected account not found."
        )
        if account.get("platform") != platform.value:
            raise ValidationException(message="Connected account does not match target platform.")

    variant: dict[str, Any] = {
        "caption": payload.caption,
        "recipient_phone": payload.recipient_phone,
        "template_name": payload.template_name,
    }
    errors, warnings = adapter.validate_post(
        variant=variant,
        media_items=[],
        account=account or {"platform": platform.value, "metadata": {}},
    )
    if payload.dry_run:
        return ok_response(
            {
                "platform": platform.value,
                "dry_run": True,
                "valid": len(errors) == 0,
                "errors": errors,
                "warnings": warnings,
            },
            message="Diagnostic dry-run validation completed.",
            request=request,
        )

    if errors:
        raise ValidationException(
            message="Payload failed platform diagnostic validation.",
            details={"errors": errors, "warnings": warnings},
        )
    if account is None:
        raise ValidationException(
            message="An owned connected account_id is required when dry_run=false."
        )

    token_service = TokenService(redis_mgr=redis_mgr, settings=settings)
    access_token = await token_service.get_valid_access_token_async(
        db, user_id=admin_user["_id"], account=account
    )
    snapshot: dict[str, Any] = {
        "caption": payload.caption,
        "recipient_phone": payload.recipient_phone,
        "template_name": payload.template_name,
        "hashtags": [],
        "media": [],
    }
    outcome = adapter.publish_post_sync(
        access_token=access_token,
        account=account,
        snapshot=snapshot,
        uploaded_media=[],
    )
    return ok_response(
        {
            "platform": platform.value,
            "dry_run": False,
            "success": outcome.success,
            "external_post_id": outcome.external_post_id,
            "external_post_url": outcome.external_post_url,
            "error_code": outcome.error_code,
            "error_message": outcome.error_message,
        },
        message="Diagnostic publish executed.",
        request=request,
    )
