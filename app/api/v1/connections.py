from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import RedirectResponse, Response
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import Settings, extract_origin, get_settings
from app.core.constants import PLATFORM_CAPABILITIES
from app.core.exceptions import AppException, NotFoundException, ValidationException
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
from app.schemas.common import ok_response
from app.schemas.social import (
    AuthorizeConnectionRequest,
    PlatformSelectAccountRequest,
    SelectAccountsRequest,
    TelegramChallengeRequest,
    TelegramConnectRequest,
    WhatsAppCloudConnectRequest,
)
from app.services.oauth_service import OAuthConnectionService

router = APIRouter(prefix="/connections", tags=["Social Connections"])


async def _start_provider_oauth(
    *,
    provider: SocialPlatform,
    request: Request,
    redirect_path: str | None,
    redirect_to_frontend: bool,
    user: dict[str, Any],
    db: AsyncDatabase,
    redis_mgr: RedisManager,
    settings: Settings,
) -> dict[str, Any]:
    service = OAuthConnectionService(db, redis_mgr, settings)
    session_id = getattr(request.state, "session_id", "")
    frontend_origin = settings.resolve_frontend_origin(request)
    redirect_uri = settings.resolve_oauth_redirect_uri(
        default_uri=service._get_callback_url(provider),
        callback_path=f"{settings.API_PREFIX}/connections/{provider.value}/callback",
        request=request,
    )
    auth_url = await service.initiate_connection(
        user_id=user["_id"],
        session_id=session_id,
        provider=provider,
        redirect_path=redirect_path,
        redirect_to_frontend=redirect_to_frontend,
        frontend_origin=frontend_origin,
        redirect_uri_override=redirect_uri,
    )
    return ok_response(
        {
            "authorization_url": auth_url,
            "provider": provider.value,
            "redirect_uri": redirect_uri,
        },
        message=f"{provider.value.title()} authorization URL generated.",
        request=request,
    )


async def _handle_provider_callback(
    *,
    provider: SocialPlatform,
    request: Request,
    code: str | None,
    state: str | None,
    error: str | None,
    redirect_to_frontend: bool,
    db: AsyncDatabase,
    redis_mgr: RedisManager,
    settings: Settings,
) -> Any:
    service = OAuthConnectionService(db, redis_mgr, settings)
    peeked_redirect, peeked_path, peeked_origin = await service.peek_connection_context(state)
    should_redirect_frontend = redirect_to_frontend or peeked_redirect
    allowed_origins = {
        norm for o in settings.ALLOWED_ORIGINS if (norm := extract_origin(o)) is not None
    }
    norm_peeked = extract_origin(peeked_origin)
    frontend_base = (
        norm_peeked
        if norm_peeked and norm_peeked in allowed_origins
        else settings.resolve_frontend_origin(request)
    )
    try:
        result = await service.handle_callback(
            provider=provider,
            code=code,
            state=state,
            error=error,
        )
    except AppException as exc:
        if should_redirect_frontend:
            err_params = urlencode(
                {
                    "provider": provider.value,
                    "status": "error",
                    "error": exc.message,
                }
            )
            err_target = f"{frontend_base}{peeked_path}?{err_params}"
            return RedirectResponse(url=err_target, status_code=302)
        raise

    if should_redirect_frontend:
        params: dict[str, str] = {
            "status": "success",
            "provider": provider.value,
            "selection_required": str(result["selection_required"]).lower(),
        }
        if result.get("selection_token"):
            params["selection_token"] = str(result["selection_token"])
        target = f"{frontend_base}{result['redirect_path']}?{urlencode(params)}"
        return RedirectResponse(url=target, status_code=302)

    return ok_response(result, message="Social OAuth callback processed.", request=request)


@router.get("/providers")
async def list_providers(
    request: Request,
    _user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = OAuthConnectionService(db, redis_mgr, settings)
    providers = [p.model_dump(mode="json") for p in service.list_providers()]
    return ok_response(providers, message="Supported social providers retrieved.", request=request)


@router.get("/status-summary")
async def get_provider_status_summary(
    request: Request,
    _user: dict[str, Any] = Depends(require_authenticated_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    """Reports configuration status for all website login and social publishing providers."""
    status = settings.integration_status
    return ok_response(
        {
            "google_login": {
                "configured": status["google"],
                "status": "configured" if status["google"] else "missing_client_secret",
            },
            "youtube": {
                "configured": status["youtube"],
                "status": "configured" if status["youtube"] else "missing_client_secret",
            },
            "x": {
                "configured": status["x"],
                "status": "configured" if status["x"] else "missing_client_secret",
            },
            "pinterest": {
                "configured": status["pinterest"],
                "status": "configured" if status["pinterest"] else "trial_access_pending",
            },
            "facebook": {
                "configured": status["facebook"],
                "status": "configured" if status["facebook"] else "verification_pending",
            },
            "instagram": {
                "configured": status["instagram"],
                "status": "configured" if status["instagram"] else "setup_pending",
            },
            "whatsapp": {
                "configured": status["whatsapp"],
                "status": "configured" if status["whatsapp"] else "setup_pending",
            },
            "linkedin": {
                "configured": status["linkedin"],
                "status": "configured" if status["linkedin"] else "setup_pending",
            },
            "telegram": {
                "configured": status["telegram"],
                "status": "configured" if status["telegram"] else "setup_pending",
            },
        },
        message="Provider configuration summary retrieved.",
        request=request,
    )


@router.get("")
async def list_connections(
    request: Request,
    platform: SocialPlatform | None = Query(default=None),
    status: ConnectionStatus | None = Query(default=None),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = OAuthConnectionService(db, redis_mgr, settings)
    accounts = await service.list_connections(user["_id"], platform=platform, status=status)
    return ok_response(
        [a.model_dump(mode="json") for a in accounts],
        message="Connected social accounts retrieved.",
        request=request,
    )


# Explicit provider OAuth endpoints organized under Swagger tag groups


@router.get(
    "/youtube/authorize",
    tags=["YouTube"],
    summary="Generate YouTube OAuth authorization URL",
)
async def youtube_authorize(
    request: Request,
    redirect_path: str | None = Query(default="/connections"),
    redirect_to_frontend: bool = Query(default=False),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return await _start_provider_oauth(
        provider=SocialPlatform.YOUTUBE,
        request=request,
        redirect_path=redirect_path,
        redirect_to_frontend=redirect_to_frontend,
        user=user,
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
    )


@router.get(
    "/youtube/callback",
    tags=["YouTube"],
    summary="YouTube OAuth callback (works directly without frontend)",
)
async def youtube_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    redirect_to_frontend: bool = Query(default=False),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> Any:
    return await _handle_provider_callback(
        provider=SocialPlatform.YOUTUBE,
        request=request,
        code=code,
        state=state,
        error=error,
        redirect_to_frontend=redirect_to_frontend,
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
    )


@router.get(
    "/x/authorize",
    tags=["X"],
    summary="Generate X OAuth 2.0 PKCE authorization URL",
)
async def x_authorize(
    request: Request,
    redirect_path: str | None = Query(default="/connections"),
    redirect_to_frontend: bool = Query(default=False),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return await _start_provider_oauth(
        provider=SocialPlatform.X,
        request=request,
        redirect_path=redirect_path,
        redirect_to_frontend=redirect_to_frontend,
        user=user,
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
    )


@router.get(
    "/x/callback",
    tags=["X"],
    summary="X OAuth 2.0 callback (works directly without frontend)",
)
async def x_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    redirect_to_frontend: bool = Query(default=False),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> Any:
    return await _handle_provider_callback(
        provider=SocialPlatform.X,
        request=request,
        code=code,
        state=state,
        error=error,
        redirect_to_frontend=redirect_to_frontend,
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
    )


@router.get(
    "/pinterest/authorize",
    tags=["Pinterest"],
    summary="Generate Pinterest OAuth authorization URL (pending trial approval)",
)
async def pinterest_authorize(
    request: Request,
    redirect_path: str | None = Query(default="/connections"),
    redirect_to_frontend: bool = Query(default=False),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return await _start_provider_oauth(
        provider=SocialPlatform.PINTEREST,
        request=request,
        redirect_path=redirect_path,
        redirect_to_frontend=redirect_to_frontend,
        user=user,
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
    )


@router.get(
    "/pinterest/callback",
    tags=["Pinterest"],
    summary="Pinterest OAuth callback (disabled until trial approval)",
)
async def pinterest_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    redirect_to_frontend: bool = Query(default=False),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> Any:
    return await _handle_provider_callback(
        provider=SocialPlatform.PINTEREST,
        request=request,
        code=code,
        state=state,
        error=error,
        redirect_to_frontend=redirect_to_frontend,
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
    )


@router.get(
    "/facebook/authorize",
    summary="Generate Facebook Pages OAuth authorization URL",
)
async def facebook_authorize(
    request: Request,
    redirect_path: str | None = Query(default="/connections"),
    redirect_to_frontend: bool = Query(default=False),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return await _start_provider_oauth(
        provider=SocialPlatform.FACEBOOK,
        request=request,
        redirect_path=redirect_path,
        redirect_to_frontend=redirect_to_frontend,
        user=user,
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
    )


@router.get(
    "/facebook/callback",
    summary="Facebook Pages OAuth callback",
)
async def facebook_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    redirect_to_frontend: bool = Query(default=False),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> Any:
    return await _handle_provider_callback(
        provider=SocialPlatform.FACEBOOK,
        request=request,
        code=code,
        state=state,
        error=error,
        redirect_to_frontend=redirect_to_frontend,
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
    )


@router.get(
    "/instagram/authorize",
    summary="Generate Instagram Unified Login OAuth authorization URL",
    description=(
        "Generates a Meta Instagram API with Unified Login URL (`https://www.facebook.com/dialog/oauth`) "
        "using `INSTAGRAM_CLIENT_ID`, `INSTAGRAM_CONFIG_ID`, `display=popup`, "
        "`override_default_response_type=true`, `response_type=code`, `prompt=login`, "
        "`redirect_uri`, and a dynamic single-use Redis OAuth state bound to the authenticated user."
    ),
)
async def instagram_authorize(
    request: Request,
    redirect_path: str | None = Query(default="/connections"),
    redirect_to_frontend: bool = Query(default=False),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return await _start_provider_oauth(
        provider=SocialPlatform.INSTAGRAM,
        request=request,
        redirect_path=redirect_path,
        redirect_to_frontend=redirect_to_frontend,
        user=user,
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
    )


@router.get(
    "/instagram/callback",
    summary="Instagram Unified Login OAuth callback",
    description=(
        "Validates single-use OAuth state, exchanges the Meta Unified Login code for a "
        "Business Integration System User Access Token, queries `/me/assigned_instagram_accounts` "
        "(without requiring a Facebook Page), and stores encrypted Instagram tokens separately."
    ),
)
async def instagram_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    redirect_to_frontend: bool = Query(default=False),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> Any:
    return await _handle_provider_callback(
        provider=SocialPlatform.INSTAGRAM,
        request=request,
        code=code,
        state=state,
        error=error,
        redirect_to_frontend=redirect_to_frontend,
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
    )


@router.get(
    "/whatsapp/authorize",
    summary="Generate WhatsApp Business Embedded Signup OAuth URL",
)
async def whatsapp_authorize(
    request: Request,
    redirect_path: str | None = Query(default="/connections"),
    redirect_to_frontend: bool = Query(default=False),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return await _start_provider_oauth(
        provider=SocialPlatform.WHATSAPP,
        request=request,
        redirect_path=redirect_path,
        redirect_to_frontend=redirect_to_frontend,
        user=user,
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
    )


@router.get(
    "/whatsapp/callback",
    summary="WhatsApp Business Embedded Signup OAuth callback",
)
async def whatsapp_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    redirect_to_frontend: bool = Query(default=False),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> Any:
    return await _handle_provider_callback(
        provider=SocialPlatform.WHATSAPP,
        request=request,
        code=code,
        state=state,
        error=error,
        redirect_to_frontend=redirect_to_frontend,
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
    )


@router.post(
    "/telegram/challenge",
    tags=["Telegram"],
    summary="Generate a single-use Telegram destination ownership challenge",
)
async def telegram_challenge(
    payload: TelegramChallengeRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = OAuthConnectionService(db, redis_mgr, settings)
    data = await service.create_telegram_challenge(
        user_id=user["_id"], chat_id=payload.chat_id
    )
    return ok_response(
        data,
        message="Telegram destination ownership challenge created.",
        request=request,
    )


@router.post(
    "/telegram/connect",
    tags=["Telegram"],
    summary="Verify Telegram channel/group ownership and bind destination to current user",
)
async def telegram_connect(
    payload: TelegramConnectRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = OAuthConnectionService(db, redis_mgr, settings)
    account = await service.connect_telegram_destination(
        user_id=user["_id"],
        chat_id=payload.chat_id,
        verification_code=payload.verification_code,
    )
    return ok_response(
        account.model_dump(mode="json"),
        message="Telegram channel/group verified and connected.",
        request=request,
    )


@router.post(
    "/whatsapp/connect",
    summary="Connect user-owned WhatsApp Business Cloud API phone number",
)
async def whatsapp_cloud_connect(
    payload: WhatsAppCloudConnectRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = OAuthConnectionService(db, redis_mgr, settings)
    account = await service.connect_whatsapp_cloud_api(
        user_id=user["_id"],
        phone_number_id=payload.phone_number_id,
        waba_id=payload.waba_id,
        access_token=payload.access_token,
    )
    return ok_response(
        account.model_dump(mode="json"),
        message="WhatsApp Business Cloud API phone number verified and connected.",
        request=request,
    )


@router.get(
    "/whatsapp/templates",
    tags=["WhatsApp"],
    summary="List message templates and approval status for a connected WhatsApp Business account",
)
async def list_whatsapp_templates(
    request: Request,
    account_id: str | None = Query(default=None, max_length=64),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    from app.integrations.whatsapp.adapter import WhatsAppAdapter
    from app.repositories.social_repository import SocialAccountRepository
    from app.services.token_service import TokenService

    repo = SocialAccountRepository(db)
    if account_id:
        acct = assert_resource_owner(
            await repo.find_owned_by_id(account_id, user["_id"]),
            user["_id"],
            not_found_message="Connected WhatsApp account not found.",
        )
        if acct.get("platform") != SocialPlatform.WHATSAPP.value:
            raise ValidationException(message="Selected account is not a WhatsApp Business account.")
    else:
        wa_accounts = await repo.list_for_user(
            user["_id"], platform=SocialPlatform.WHATSAPP, status=ConnectionStatus.CONNECTED
        )
        if not wa_accounts:
            return ok_response(
                {"supported": False, "templates": [], "reason": "No connected WhatsApp Business account found."},
                message="No connected WhatsApp Business account.",
                request=request,
            )
        acct = wa_accounts[0]

    waba_id = str((acct.get("metadata") or {}).get("waba_id") or "").strip()
    if not waba_id:
        return ok_response(
            {
                "supported": False,
                "templates": [],
                "reason": "WhatsApp Business Account ID (WABA ID) is not stored on this connection; reconnect with WABA ID to load templates.",
            },
            message="WABA ID missing for template lookup.",
            request=request,
        )

    token_svc = TokenService(redis_mgr=redis_mgr, settings=settings)
    access_token = await token_svc.get_valid_access_token_async(db, user_id=user["_id"], account=acct)
    adapter = WhatsAppAdapter(settings)
    templates = await adapter.fetch_message_templates(access_token=access_token, waba_id=waba_id)
    return ok_response(
        {"supported": True, "waba_id": waba_id, "templates": templates},
        message="WhatsApp message templates retrieved.",
        request=request,
    )


@router.get(
    "/telegram/{account_id}/avatar",
    tags=["Telegram"],
    summary="Fetch chat avatar image for a connected Telegram destination without exposing bot token",
)
async def get_telegram_chat_avatar(
    account_id: str,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> Response:
    from app.integrations.telegram.adapter import TelegramAdapter
    from app.repositories.social_repository import SocialAccountRepository

    repo = SocialAccountRepository(db)
    acct = assert_resource_owner(
        await repo.find_owned_by_id(account_id, user["_id"]),
        user["_id"],
        not_found_message="Connected Telegram account not found.",
    )
    if acct.get("platform") != SocialPlatform.TELEGRAM.value:
        raise NotFoundException(message="Account is not a Telegram connection.")
    file_id = str((acct.get("metadata") or {}).get("photo_file_id") or "")
    if not file_id:
        raise NotFoundException(message="Telegram destination has no profile photo.")
    adapter = TelegramAdapter(settings)
    res = await adapter.fetch_chat_avatar_bytes(file_id)
    if not res:
        raise NotFoundException(message="Telegram profile photo unavailable.")
    img_bytes, content_type = res
    return Response(content=img_bytes, media_type=content_type)


@router.get(
    "/telegram/webhook",
    tags=["Telegram"],
    summary="Inspect current Telegram Bot API webhook configuration (admin only)",
)
async def get_telegram_webhook_status(
    request: Request,
    _admin: dict[str, Any] = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    from app.integrations.telegram.adapter import TelegramAdapter

    adapter = TelegramAdapter(settings)
    info = await adapter.get_webhook_info()
    return ok_response(
        {
            "url": info.get("url") or "",
            "has_custom_certificate": bool(info.get("has_custom_certificate")),
            "pending_update_count": int(info.get("pending_update_count") or 0),
            "last_error_date": info.get("last_error_date"),
            "last_error_message": adapter._sanitize_error(str(info.get("last_error_message") or "")) or None,
            "allowed_updates": info.get("allowed_updates") or [],
            "secret_configured": bool((settings.TELEGRAM_WEBHOOK_SECRET or "").strip()),
        },
        message="Telegram webhook info retrieved.",
        request=request,
    )


@router.post(
    "/telegram/webhook",
    tags=["Telegram"],
    summary="Configure Telegram Bot API HTTPS webhook with secret token (admin only)",
)
async def configure_telegram_webhook(
    request: Request,
    webhook_url: str = Query(..., min_length=12, max_length=512),
    _admin: dict[str, Any] = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    from app.integrations.telegram.adapter import TelegramAdapter

    if not webhook_url.startswith("https://"):
        raise ValidationException(message="Telegram webhooks require an HTTPS URL.")
    adapter = TelegramAdapter(settings)
    secret = (settings.TELEGRAM_WEBHOOK_SECRET or "").strip() or None
    await adapter.set_webhook(url=webhook_url.strip(), secret_token=secret)
    return ok_response(
        {"configured": True, "url": webhook_url.strip(), "secret_token_enabled": bool(secret)},
        message="Telegram webhook configured.",
        request=request,
    )


# Generic provider endpoints


@router.get("/{provider}/authorize")
async def authorize_connection_get(
    provider: SocialPlatform,
    request: Request,
    redirect_path: str | None = Query(default="/connections"),
    redirect_to_frontend: bool = Query(default=False),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return await _start_provider_oauth(
        provider=provider,
        request=request,
        redirect_path=redirect_path,
        redirect_to_frontend=redirect_to_frontend,
        user=user,
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
    )


@router.post("/{provider}/authorize")
async def authorize_connection(
    provider: SocialPlatform,
    request: Request,
    payload: AuthorizeConnectionRequest | None = None,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return await _start_provider_oauth(
        provider=provider,
        request=request,
        redirect_path=payload.redirect_path if payload else None,
        redirect_to_frontend=bool(payload.redirect_to_frontend) if payload else False,
        user=user,
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
    )


@router.get("/{provider}/callback")
async def connection_callback(
    provider: SocialPlatform,
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    redirect_to_frontend: bool = Query(default=False),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> Any:
    return await _handle_provider_callback(
        provider=provider,
        request=request,
        code=code,
        state=state,
        error=error,
        redirect_to_frontend=redirect_to_frontend,
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
    )


@router.get("/{provider}/available-accounts")
async def get_available_accounts(
    provider: SocialPlatform,
    request: Request,
    selection_token: str = Query(..., min_length=16),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = OAuthConnectionService(db, redis_mgr, settings)
    candidates = await service.get_available_accounts(
        user_id=user["_id"],
        provider=provider,
        selection_token=selection_token,
    )
    return ok_response(
        [c.model_dump(mode="json") for c in candidates],
        message="Available accounts retrieved.",
        request=request,
    )


@router.get("/{provider}/connect")
async def connect_provider_alias(
    provider: SocialPlatform,
    request: Request,
    redirect_path: str | None = Query(default="/connections"),
    redirect_to_frontend: bool = Query(default=False),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return await _start_provider_oauth(
        provider=provider,
        request=request,
        redirect_path=redirect_path,
        redirect_to_frontend=redirect_to_frontend,
        user=user,
        db=db,
        redis_mgr=redis_mgr,
        settings=settings,
    )


@router.get("/{provider}/status")
async def get_provider_connection_status(
    provider: SocialPlatform,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = OAuthConnectionService(db, redis_mgr, settings)
    configured, reason = settings.validate_platform_config(provider.value)
    accounts = await service.list_connections(user["_id"], platform=provider)
    return ok_response(
        {
            "provider": provider.value,
            "display_name": PLATFORM_CAPABILITIES[provider].display_name,
            "configured": configured,
            "availability_status": service._availability_status(provider, configured),
            "reason": reason,
            "connected": any(a.status == ConnectionStatus.CONNECTED for a in accounts),
            "connected_count": len(accounts),
            "accounts": [a.model_dump(mode="json") for a in accounts],
        },
        message=f"{provider.value.title()} connection status retrieved.",
        request=request,
    )


@router.get("/{provider}/accounts")
async def list_provider_accounts(
    provider: SocialPlatform,
    request: Request,
    selection_token: str | None = Query(default=None, min_length=16),
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = OAuthConnectionService(db, redis_mgr, settings)
    if selection_token:
        candidates = await service.get_available_accounts(
            user_id=user["_id"],
            provider=provider,
            selection_token=selection_token,
        )
        return ok_response(
            [c.model_dump(mode="json") for c in candidates],
            message="Available accounts retrieved.",
            request=request,
        )
    accounts = await service.list_connections(user["_id"], platform=provider)
    return ok_response(
        [a.model_dump(mode="json") for a in accounts],
        message=f"Connected {provider.value} accounts retrieved.",
        request=request,
    )


@router.post("/{provider}/select-account")
async def select_single_platform_account(
    provider: SocialPlatform,
    payload: PlatformSelectAccountRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = OAuthConnectionService(db, redis_mgr, settings)
    if payload.selection_token and payload.platform_account_ids:
        connected = await service.select_accounts(
            user_id=user["_id"],
            provider=provider,
            selection_token=payload.selection_token,
            platform_account_ids=payload.platform_account_ids,
        )
        return ok_response(
            [a.model_dump(mode="json") for a in connected],
            message="Social accounts connected successfully.",
            request=request,
        )
    if payload.account_id:
        primary = await service.set_primary_platform_account(
            user_id=user["_id"],
            platform=provider,
            account_id=payload.account_id,
            board_id=payload.board_id,
        )
        return ok_response(
            primary.model_dump(mode="json"),
            message=f"Primary {provider.value} account updated.",
            request=request,
        )
    raise ValidationException(
        message="Provide either account_id or (selection_token and platform_account_ids)."
    )


@router.post("/{provider}/select-accounts")
async def select_accounts(
    provider: SocialPlatform,
    payload: SelectAccountsRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = OAuthConnectionService(db, redis_mgr, settings)
    connected = await service.select_accounts(
        user_id=user["_id"],
        provider=provider,
        selection_token=payload.selection_token,
        platform_account_ids=payload.platform_account_ids,
    )
    return ok_response(
        [a.model_dump(mode="json") for a in connected],
        message="Social accounts connected successfully.",
        request=request,
    )


@router.post("/{provider}/test")
async def test_platform_connection(
    provider: SocialPlatform,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = OAuthConnectionService(db, redis_mgr, settings)
    result = await service.test_platform_connections(user_id=user["_id"], platform=provider)
    return ok_response(
        result,
        message=f"{provider.value.title()} connection test completed.",
        request=request,
    )


@router.get("/{account_id}")
async def get_connection(
    account_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = OAuthConnectionService(db, redis_mgr, settings)
    account = await service.get_connection(user["_id"], account_id)
    return ok_response(
        account.model_dump(mode="json"),
        message="Connected account retrieved.",
        request=request,
    )


@router.post("/{account_id}/reconnect")
async def reconnect_connection(
    account_id: str,
    request: Request,
    payload: AuthorizeConnectionRequest | None = None,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = OAuthConnectionService(db, redis_mgr, settings)
    account = await service.get_connection(user["_id"], account_id)
    session_id = getattr(request.state, "session_id", "")
    frontend_origin = settings.resolve_frontend_origin(request)
    redirect_uri = settings.resolve_oauth_redirect_uri(
        default_uri=service._get_callback_url(account.platform),
        callback_path=f"{settings.API_PREFIX}/connections/{account.platform.value}/callback",
        request=request,
    )
    auth_url = await service.initiate_connection(
        user_id=user["_id"],
        session_id=session_id,
        provider=account.platform,
        redirect_path=payload.redirect_path if payload else None,
        redirect_to_frontend=bool(payload.redirect_to_frontend) if payload else False,
        reconnect_account_id=account.id,
        frontend_origin=frontend_origin,
        redirect_uri_override=redirect_uri,
    )
    return ok_response(
        {"authorization_url": auth_url, "provider": account.platform.value},
        message="Reconnection authorization URL generated.",
        request=request,
    )


@router.post("/{account_id}/validate")
async def validate_connection(
    account_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = OAuthConnectionService(db, redis_mgr, settings)
    updated = await service.validate_connection(user["_id"], account_id)
    return ok_response(
        updated.model_dump(mode="json"),
        message="Connection validation completed.",
        request=request,
    )


@router.delete("/{account_id}")
async def disconnect_connection(
    account_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_verified_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = OAuthConnectionService(db, redis_mgr, settings)
    try:
        platform = SocialPlatform(account_id.lower())
    except ValueError:
        await service.disconnect_connection(user["_id"], account_id)
        return ok_response(None, message="Social account disconnected.", request=request)

    disconnected_count = await service.disconnect_platform_connections(
        user_id=user["_id"], platform=platform
    )
    return ok_response(
        {"platform": platform.value, "disconnected_count": disconnected_count},
        message=f"{platform.value.title()} account(s) disconnected.",
        request=request,
    )
