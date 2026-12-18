from typing import Any
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import EmailStr
from pymongo.asynchronous.database import AsyncDatabase

from app.core.config import (
    Settings,
    extract_origin,
    extract_request_host_info,
    get_settings,
    is_https_request,
)
from app.core.constants import ErrorCode
from app.core.exceptions import AppException, UnauthorizedException
from app.core.redis import RedisManager
from app.core.security import decode_access_token, generate_opaque_token
from app.dependencies import (
    enforce_csrf_if_cookie_auth,
    get_current_user,
    get_db,
    get_optional_user,
    get_redis,
    require_authenticated_user,
)
from app.enums.user import AuthProvider
from app.middleware.rate_limit import rate_limit
from app.repositories.user_repository import SessionRepository
from app.schemas.auth import (
    AuthSessionResult,
    ChangePasswordRequest,
    ForgotPasswordRequest,
    GoogleLoginCodeExchangeRequest,
    LinkEmailCompleteRequest,
    LoginRequest,
    RefreshRequest,
    RegisterRequest,
    ResendOtpRequest,
    ResetPasswordRequest,
    TwoFactorActionRequest,
    TwoFactorVerifyRequest,
    Verify2faLoginRequest,
    VerifyEmailRequest,
    VerifyPasswordResetOtpRequest,
)
from app.schemas.common import ErrorResponse, get_request_id, ok_response
from app.services.auth_service import AuthService, _user_doc_to_public

router = APIRouter(prefix="/auth", tags=["Authentication"])
google_router = APIRouter(prefix="/auth/google", tags=["Google Login"])


def _client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else None


@router.post(
    "/register",
    status_code=201,
    summary="Register a new user account",
    description=(
        "Creates a new unverified user account after normalizing email (trimmed lowercase) "
        "and checking for existing manual or social OAuth accounts."
    ),
    responses={
        409: {
            "model": ErrorResponse,
            "description": "This email is already registered. Please log in instead.",
        }
    },
    dependencies=[
        Depends(
            rate_limit(
                "auth_register", limit=10, window_seconds=60, per_user_if_authenticated=False
            )
        )
    ],
)
async def register(
    payload: RegisterRequest,
    request: Request,
    response: Response,
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    result = await service.register(
        payload,
        ip_address=_client_ip(request),
        user_agent=request.headers.get("User-Agent"),
    )
    service.set_auth_cookies(response, result, request=request)
    return ok_response(
        result.model_dump(mode="json"),
        message="Account created successfully. Please verify your email to unlock all features.",
        request=request,
    )


@router.get(
    "/check-email",
    summary="Check whether an email address is available for registration",
    dependencies=[
        Depends(
            rate_limit(
                "auth_check_email", limit=60, window_seconds=60, per_user_if_authenticated=False
            )
        )
    ],
)
async def check_email_availability(
    request: Request,
    email: EmailStr = Query(...),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    result = await service.check_email_availability(str(email))
    return ok_response(
        result,
        message=result["message"] or "Email address is available.",
        request=request,
    )


@router.post(
    "/login",
    summary="Login with email and password (supports Two-Step Verification)",
    description=(
        "Validates email and password. When Two-Step Verification is disabled, issues access and "
        "refresh tokens immediately. When enabled, sends a 6-digit OTP to the user's registered "
        "email and returns requires_2fa=true with a temporary challenge_id."
    ),
    responses={
        401: {"model": ErrorResponse, "description": "Invalid credentials or account locked"},
        429: {"model": ErrorResponse, "description": "Rate limit exceeded"},
        502: {"model": ErrorResponse, "description": "OTP email delivery failed"},
    },
    dependencies=[
        Depends(
            rate_limit("auth_login", limit=15, window_seconds=60, per_user_if_authenticated=False)
        )
    ],
)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    result = await service.login(
        payload,
        ip_address=_client_ip(request),
        user_agent=request.headers.get("User-Agent"),
    )
    if result.requires_2fa:
        service.clear_auth_cookies(response, request=request)
        return {
            "success": True,
            "requires_2fa": True,
            "challenge_id": result.challenge_id,
            "expires_in": result.expires_in,
            "message": "Verification code sent to your registered email.",
            "data": result.model_dump(mode="json"),
            "request_id": get_request_id(request),
        }

    service.set_auth_cookies(response, result, request=request)
    return ok_response(
        result.model_dump(mode="json"),
        message="Logged in successfully.",
        request=request,
    )


@router.post(
    "/2fa/verify-login",
    summary="Complete Two-Step Verification login",
    description=(
        "Verifies the 6-digit email OTP for a pending login challenge and issues full JWT access "
        "and refresh tokens."
    ),
    responses={
        401: {"model": ErrorResponse, "description": "Invalid, expired, or used OTP"},
        429: {"model": ErrorResponse, "description": "Max verification attempts or rate limit exceeded"},
    },
    dependencies=[
        Depends(
            rate_limit(
                "auth_2fa_verify_login", limit=15, window_seconds=60, per_user_if_authenticated=False
            )
        )
    ],
)
async def verify_2fa_login(
    payload: Verify2faLoginRequest,
    request: Request,
    response: Response,
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    result = await service.verify_2fa_login(
        challenge_id=payload.challenge_id,
        otp=payload.otp,
        ip_address=_client_ip(request),
        user_agent=request.headers.get("User-Agent"),
    )
    service.set_auth_cookies(response, result, request=request)
    return ok_response(
        result.model_dump(mode="json"),
        message="Two-Step Verification complete. Signed in successfully.",
        request=request,
    )


@router.post(
    "/2fa/resend-otp",
    summary="Resend OTP for an authorized verification challenge",
    description=(
        "Generates and emails a fresh 6-digit verification code for an active OTP challenge "
        "(login 2FA, enable/disable 2FA, or password reset), enforcing a 60-second cooldown."
    ),
    responses={
        401: {"model": ErrorResponse, "description": "Challenge invalid, expired, or unauthorized"},
        429: {"model": ErrorResponse, "description": "60-second cooldown or resend limit active"},
        502: {"model": ErrorResponse, "description": "Email delivery failed"},
    },
    dependencies=[
        Depends(
            rate_limit(
                "auth_2fa_resend_otp", limit=10, window_seconds=60, per_user_if_authenticated=False
            )
        )
    ],
)
async def resend_otp(
    payload: ResendOtpRequest,
    request: Request,
    current_user: dict[str, Any] | None = Depends(get_optional_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    result = await service.resend_otp_challenge(
        challenge_id=payload.challenge_id,
        current_user=current_user,
    )
    return ok_response(
        result.model_dump(mode="json"),
        message="A new verification code has been sent to your registered email.",
        request=request,
    )


@router.get(
    "/2fa/status",
    summary="Get current user's Two-Step Verification security status",
    description="Returns persisted Two-Step Verification settings, method, masked email, and IST timestamps.",
    responses={
        401: {"model": ErrorResponse, "description": "Authentication required"},
    },
)
async def get_two_factor_status(
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    status_out = await service.get_two_factor_status(user)
    return ok_response(
        status_out.model_dump(mode="json"),
        message="Two-Step Verification status retrieved.",
        request=request,
    )


@router.post(
    "/2fa/enable/request",
    summary="Request OTP to enable Two-Step Verification",
    description=(
        "Requires verified email and password confirmation (manual accounts) or Google reauthentication "
        "(Google OAuth-only accounts), then sends a 6-digit OTP to the user's registered email."
    ),
    responses={
        401: {"model": ErrorResponse, "description": "Password or reauthentication failed"},
        409: {"model": ErrorResponse, "description": "Two-Step Verification is already enabled"},
        422: {"model": ErrorResponse, "description": "Email must be verified first"},
        429: {"model": ErrorResponse, "description": "Rate limit or daily limit exceeded"},
        502: {"model": ErrorResponse, "description": "OTP email delivery failed"},
    },
    dependencies=[
        Depends(rate_limit("auth_2fa_enable_req", limit=10, window_seconds=60))
    ],
)
async def request_enable_2fa(
    payload: TwoFactorActionRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    session_id = getattr(request.state, "session_id", None)
    challenge = await service.request_enable_2fa(
        user,
        payload,
        session_id=session_id,
        ip_address=_client_ip(request),
    )
    return ok_response(
        challenge.model_dump(mode="json"),
        message="Verification code sent to your registered email.",
        request=request,
    )


@router.post(
    "/2fa/enable/verify",
    summary="Verify OTP and enable Two-Step Verification",
    description=(
        "Validates the 6-digit OTP for enabling Two-Step Verification, updates the database, "
        "and sends a security notification email."
    ),
    responses={
        401: {"model": ErrorResponse, "description": "Invalid or expired OTP"},
        429: {"model": ErrorResponse, "description": "Maximum verification attempts exceeded"},
    },
    dependencies=[
        Depends(rate_limit("auth_2fa_enable_verify", limit=15, window_seconds=60))
    ],
)
async def verify_enable_2fa(
    payload: TwoFactorVerifyRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    status_out = await service.verify_enable_2fa(
        user,
        challenge_id=payload.challenge_id,
        otp=payload.otp,
        ip_address=_client_ip(request),
    )
    return ok_response(
        status_out.model_dump(mode="json"),
        message="Two-Step Verification has been enabled.",
        request=request,
    )


@router.post(
    "/2fa/disable/request",
    summary="Request OTP to disable Two-Step Verification",
    description=(
        "Requires password confirmation (manual accounts) or Google reauthentication "
        "(Google OAuth-only accounts), then sends a 6-digit OTP to the user's registered email."
    ),
    responses={
        401: {"model": ErrorResponse, "description": "Password or reauthentication failed"},
        409: {"model": ErrorResponse, "description": "Two-Step Verification is currently disabled"},
        429: {"model": ErrorResponse, "description": "Rate limit or daily limit exceeded"},
        502: {"model": ErrorResponse, "description": "OTP email delivery failed"},
    },
    dependencies=[
        Depends(rate_limit("auth_2fa_disable_req", limit=10, window_seconds=60))
    ],
)
async def request_disable_2fa(
    payload: TwoFactorActionRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    session_id = getattr(request.state, "session_id", None)
    challenge = await service.request_disable_2fa(
        user,
        payload,
        session_id=session_id,
        ip_address=_client_ip(request),
    )
    return ok_response(
        challenge.model_dump(mode="json"),
        message="Verification code sent to your registered email.",
        request=request,
    )


@router.post(
    "/2fa/disable/verify",
    summary="Verify OTP and disable Two-Step Verification",
    description=(
        "Validates the 6-digit OTP for disabling Two-Step Verification, updates the database, "
        "and sends a security notification email."
    ),
    responses={
        401: {"model": ErrorResponse, "description": "Invalid or expired OTP"},
        429: {"model": ErrorResponse, "description": "Maximum verification attempts exceeded"},
    },
    dependencies=[
        Depends(rate_limit("auth_2fa_disable_verify", limit=15, window_seconds=60))
    ],
)
async def verify_disable_2fa(
    payload: TwoFactorVerifyRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    status_out = await service.verify_disable_2fa(
        user,
        challenge_id=payload.challenge_id,
        otp=payload.otp,
        ip_address=_client_ip(request),
    )
    return ok_response(
        status_out.model_dump(mode="json"),
        message="Two-Step Verification has been disabled.",
        request=request,
    )


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    session_id = getattr(request.state, "session_id", "")
    await service.logout(user["_id"], session_id)
    service.clear_auth_cookies(response, request=request)
    return ok_response(None, message="Logged out successfully.", request=request)


@router.post("/logout-all")
async def logout_all(
    request: Request,
    response: Response,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    revoked_count = await service.logout_all(user["_id"])
    service.clear_auth_cookies(response, request=request)
    return ok_response(
        {"revoked_sessions": revoked_count},
        message="Logged out from all devices.",
        request=request,
    )


@router.post(
    "/refresh",
    dependencies=[
        Depends(
            rate_limit("auth_refresh", limit=30, window_seconds=60, per_user_if_authenticated=False)
        )
    ],
)
async def refresh_tokens(
    request: Request,
    response: Response,
    payload: RefreshRequest | None = None,
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    cookie_refresh = request.cookies.get(settings.REFRESH_COOKIE_NAME)
    body_refresh = payload.refresh_token if payload else None

    if cookie_refresh and not body_refresh:
        enforce_csrf_if_cookie_auth(request, settings)
        raw_refresh = cookie_refresh
    elif body_refresh:
        raw_refresh = body_refresh
    else:
        raise UnauthorizedException(
            message="Refresh credentials are missing.",
            code=ErrorCode.TOKEN_INVALID,
        )

    service = AuthService(db, redis_mgr, settings)
    result = await service.refresh_session(raw_refresh, ip_address=_client_ip(request))
    service.set_auth_cookies(response, result, request=request)
    return ok_response(
        result.model_dump(mode="json"),
        message="Session refreshed successfully.",
        request=request,
    )


@router.get("/me")
async def get_me(
    request: Request,
    user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    return ok_response(
        _user_doc_to_public(user).model_dump(mode="json"),
        message="Current user fetched successfully.",
        request=request,
    )


@router.get("/session")
async def get_session_status(
    request: Request,
    response: Response,
    user: dict[str, Any] | None = Depends(get_optional_user),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    if user is None:
        if not request.cookies.get(settings.REFRESH_COOKIE_NAME) and request.cookies.get(
            settings.CSRF_COOKIE_NAME
        ):
            response.delete_cookie(
                settings.CSRF_COOKIE_NAME,
                domain=settings.COOKIE_DOMAIN,
                path="/",
            )
        session_info = AuthSessionResult(
            is_authenticated=False,
            is_verified=False,
            verification_required=False,
            show_verification_popup=False,
            user=None,
        )
    else:
        is_verified = bool(user.get("is_verified", False))
        session_info = AuthSessionResult(
            is_authenticated=True,
            is_verified=is_verified,
            verification_required=not is_verified,
            show_verification_popup=not is_verified,
            user=_user_doc_to_public(user),
            requires_email_completion=bool(user.get("requires_email_completion", False)),
        )
    return ok_response(
        session_info.model_dump(mode="json"),
        message="Session status retrieved.",
        request=request,
    )


@router.post(
    "/send-verification",
    summary="Send email verification link",
    description=(
        "Sends a single-use verification email with a 'Verify Email' CTA button pointing to "
        "${FRONTEND_URL}/verify-email?token=${token}, subject to resend cooldown and daily limits."
    ),
    responses={
        429: {"model": ErrorResponse, "description": "Resend cooldown or daily limit exceeded"},
        502: {"model": ErrorResponse, "description": "Verification email delivery failed"},
        503: {"model": ErrorResponse, "description": "Transactional email service unconfigured"},
    },
)
async def send_verification(
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    data = await service.send_verification_email(user)
    return ok_response(
        data,
        message=(
            "Email is already verified."
            if data.get("already_verified")
            else "Verification email sent successfully. Please check your inbox."
        ),
        request=request,
    )


async def _has_active_session(
    request: Request, db: AsyncDatabase, settings: Settings
) -> bool:
    """Safely inspect Bearer/cookie session presence without rejecting verify-email with CSRF."""
    token: str | None = None
    auth_header = request.headers.get("Authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        token = auth_header.split(" ", 1)[1].strip() or None
    if not token:
        token = request.cookies.get(settings.ACCESS_COOKIE_NAME)
    if not token:
        return False
    try:
        payload = decode_access_token(token, settings)
        session = await SessionRepository(db).find_active_by_id(str(payload["sid"]))
        return session is not None and str(session.get("user_id")) == str(payload["sub"])
    except Exception:
        return False


def _verification_redirect_url(
    *, settings: Settings, authenticated: bool, request: Request | None = None
) -> str:
    base = settings.resolve_frontend_origin(request)
    target_path = "/dashboard" if authenticated else "/login"
    return f"{base}{target_path}?verified=true"


@router.get(
    "/verify-email",
    summary="Verify email link handler with optional frontend redirect",
    description=(
        "Validates a single-use verification token via GET query string. When redirect=true, "
        "redirects authenticated users to FRONTEND_URL/dashboard or unauthenticated users to "
        "FRONTEND_URL/login; when redirect=false, returns JSON with redirect_url."
    ),
    dependencies=[
        Depends(
            rate_limit(
                "auth_verify_email_get",
                limit=20,
                window_seconds=60,
                per_user_if_authenticated=False,
            )
        )
    ],
)
async def verify_email_get(
    request: Request,
    token: str = Query(..., min_length=16, max_length=512),
    redirect: bool = Query(default=False),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> Any:
    service = AuthService(db, redis_mgr, settings)
    base = settings.resolve_frontend_origin(request)
    try:
        user_public = await service.verify_email(token)
    except UnauthorizedException as exc:
        if redirect:
            qs = urlencode({"status": "error", "code": exc.code, "can_resend": "true"})
            return RedirectResponse(url=f"{base}/verify-email?{qs}", status_code=302)
        raise

    is_logged_in = await _has_active_session(request, db, settings)
    redirect_url = _verification_redirect_url(
        settings=settings, authenticated=is_logged_in, request=request
    )
    if redirect:
        return RedirectResponse(url=redirect_url, status_code=302)
    return ok_response(
        {
            "is_verified": True,
            "verification_required": False,
            "show_verification_popup": False,
            "redirect_url": redirect_url,
            "user": user_public.model_dump(mode="json"),
        },
        message="Email verified successfully!",
        request=request,
    )


@router.post(
    "/verify-email",
    summary="Verify email using single-use token",
    description=(
        "Validates and consumes the verification token from ${FRONTEND_URL}/verify-email?token=..., "
        "marks user email verified, and clears popup/verification flags."
    ),
    responses={
        401: {"model": ErrorResponse, "description": "Verification token invalid, expired, or used"},
    },
    dependencies=[
        Depends(
            rate_limit(
                "auth_verify_email", limit=20, window_seconds=60, per_user_if_authenticated=False
            )
        )
    ],
)
async def verify_email(
    payload: VerifyEmailRequest,
    request: Request,
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    user_public = await service.verify_email(payload.token)
    is_logged_in = await _has_active_session(request, db, settings)
    redirect_url = _verification_redirect_url(settings=settings, authenticated=is_logged_in)
    return ok_response(
        {
            "is_verified": True,
            "verification_required": False,
            "show_verification_popup": False,
            "redirect_url": redirect_url,
            "user": user_public.model_dump(mode="json"),
        },
        message="Email verified successfully!",
        request=request,
    )


@router.post("/complete-email")
async def complete_social_email(
    payload: LinkEmailCompleteRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    updated_user = await service.complete_social_email(user, payload.email)
    return ok_response(
        {
            "user": updated_user.model_dump(mode="json"),
            "verification_required": True,
            "show_verification_popup": True,
        },
        message="Email updated. Please verify your email address.",
        request=request,
    )


@router.post(
    "/forgot-password",
    summary="Request password reset 6-digit OTP",
    description=(
        "Normalizes email, generates a 6-digit OTP for eligible password-based accounts, sends it "
        "via SMTP, and returns a generic anti-enumeration challenge response."
    ),
    responses={
        429: {"model": ErrorResponse, "description": "60-second resend cooldown or rate limit active"},
        502: {"model": ErrorResponse, "description": "Email delivery failed"},
        503: {"model": ErrorResponse, "description": "Transactional email service unconfigured"},
    },
    dependencies=[
        Depends(
            rate_limit(
                "auth_forgot_pw", limit=10, window_seconds=60, per_user_if_authenticated=False
            )
        )
    ],
)
async def forgot_password(
    payload: ForgotPasswordRequest,
    request: Request,
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    challenge = await service.forgot_password(payload.email, ip_address=_client_ip(request))
    return ok_response(
        challenge.model_dump(mode="json"),
        message="If an eligible account with that email exists, a 6-digit verification code has been sent.",
        request=request,
    )


@router.post(
    "/forgot-password/verify-otp",
    summary="Verify password reset OTP",
    description=(
        "Validates the 6-digit password reset OTP (5-minute expiry, max 5 attempts) and returns a "
        "short-lived, single-use password reset authorization token."
    ),
    responses={
        401: {"model": ErrorResponse, "description": "Invalid, expired, or consumed OTP"},
        429: {"model": ErrorResponse, "description": "Max verification attempts exceeded"},
    },
    dependencies=[
        Depends(
            rate_limit(
                "auth_forgot_pw_verify",
                limit=15,
                window_seconds=60,
                per_user_if_authenticated=False,
            )
        )
    ],
)
async def verify_forgot_password_otp(
    payload: VerifyPasswordResetOtpRequest,
    request: Request,
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    data = await service.verify_password_reset_otp(
        challenge_id=payload.challenge_id,
        otp=payload.otp,
        ip_address=_client_ip(request),
    )
    return ok_response(
        data,
        message="Verification code confirmed. You may now set a new password.",
        request=request,
    )


@router.post(
    "/reset-password",
    summary="Set new password using reset authorization token",
    description=(
        "Validates password strength (minimum 12 characters, mixed case, digit/symbol, no common "
        "compromised passwords), consumes the single-use reset token, revokes all active sessions, "
        "and emails a password change confirmation."
    ),
    responses={
        401: {"model": ErrorResponse, "description": "Invalid or expired reset token"},
        422: {"model": ErrorResponse, "description": "Password validation failed"},
    },
    dependencies=[
        Depends(
            rate_limit(
                "auth_reset_pw", limit=10, window_seconds=60, per_user_if_authenticated=False
            )
        )
    ],
)
async def reset_password(
    payload: ResetPasswordRequest,
    request: Request,
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    await service.reset_password(
        payload.token,
        payload.new_password,
        ip_address=_client_ip(request),
    )
    return ok_response(
        {"reset": True},
        message="Your password has been reset successfully. Please log in with your new password.",
        request=request,
    )


@router.post("/change-password")
async def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    session_id = getattr(request.state, "session_id", None)
    await service.change_password(user, payload, current_session_id=session_id)
    return ok_response(None, message="Password changed successfully.", request=request)


@router.get("/sessions")
async def list_sessions(
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    current_session_id = getattr(request.state, "session_id", None)
    sessions = await service.list_sessions(user["_id"], current_session_id)
    return ok_response(
        [s.model_dump(mode="json") for s in sessions],
        message="Active sessions retrieved.",
        request=request,
    )


@router.delete("/sessions/{session_id}")
async def revoke_session(
    session_id: str,
    request: Request,
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    service = AuthService(db, redis_mgr, settings)
    await service.revoke_session(user["_id"], session_id)
    return ok_response(None, message="Session revoked successfully.", request=request)


_OAUTH_BIND_COOKIE = "sh_oauth_bind"


def _can_bind_oauth_browser_cookie(request: Request, redirect_uri: str) -> bool:
    callback_host = urlparse(redirect_uri).hostname
    _, _, req_host = extract_request_host_info(request)
    return bool(callback_host and req_host and callback_host.lower() == req_host.lower())


def _set_oauth_bind_cookie(
    response: Response, bind_token: str, settings: Settings, request: Request | None = None
) -> None:
    response.set_cookie(
        key=_OAUTH_BIND_COOKIE,
        value=bind_token,
        httponly=True,
        secure=bool(settings.COOKIE_SECURE or is_https_request(request)),
        samesite="lax",
        domain=settings.resolve_cookie_domain(request),
        max_age=600,
        path=f"{settings.API_PREFIX}/auth",
    )


def _clear_oauth_bind_cookie(
    response: Response, settings: Settings, request: Request | None = None
) -> None:
    for dom in dict.fromkeys([settings.resolve_cookie_domain(request), None]):
        response.delete_cookie(
            key=_OAUTH_BIND_COOKIE,
            domain=dom,
            path=f"{settings.API_PREFIX}/auth",
        )


def _resolve_allowlisted_frontend_base(
    settings: Settings, frontend_origin: str | None = None, request: Request | None = None
) -> str:
    if frontend_origin:
        norm = extract_origin(frontend_origin)
        allowed = {
            a_norm for o in settings.ALLOWED_ORIGINS if (a_norm := extract_origin(o)) is not None
        }
        if norm and norm in allowed:
            return norm
    return settings.resolve_frontend_origin(request)


def _frontend_oauth_success_redirect(
    service: AuthService,
    result: AuthSessionResult,
    settings: Settings,
    *,
    frontend_origin: str | None = None,
    request: Request | None = None,
) -> RedirectResponse:
    """Build strict allowlisted frontend redirect after browser OAuth login or 2FA/reauth."""
    frontend_base = _resolve_allowlisted_frontend_base(settings, frontend_origin, request)
    if result.reauth_token:
        qs = urlencode({"status": "reauth_success", "reauth_token": result.reauth_token})
        target = f"{frontend_base}/auth/callback?{qs}"
        redirect_resp = RedirectResponse(url=target, status_code=302)
        _clear_oauth_bind_cookie(redirect_resp, settings, request)
        return redirect_resp

    if result.requires_2fa:
        qs = urlencode(
            {
                "status": "2fa_required",
                "challenge_id": result.challenge_id or "",
                "expires_in": str(result.expires_in or 300),
                "resend_after": str(result.resend_after or 60),
                "masked_email": result.masked_email or "",
            }
        )
        target = f"{frontend_base}/auth/callback?{qs}"
        redirect_resp = RedirectResponse(url=target, status_code=302)
        _clear_oauth_bind_cookie(redirect_resp, settings, request)
        service.clear_auth_cookies(redirect_resp, request=request)
        return redirect_resp

    qs = urlencode({"status": "success", "verified": str(result.is_verified).lower()})
    target = f"{frontend_base}/auth/callback?{qs}"
    redirect_resp = RedirectResponse(url=target, status_code=302)
    _clear_oauth_bind_cookie(redirect_resp, settings, request)
    service.set_auth_cookies(redirect_resp, result, request=request)
    return redirect_resp


def _frontend_oauth_error_redirect(
    message: str,
    settings: Settings,
    *,
    frontend_origin: str | None = None,
    request: Request | None = None,
) -> RedirectResponse:
    """Build strict allowlisted frontend error redirect for browser OAuth login."""
    frontend_base = _resolve_allowlisted_frontend_base(settings, frontend_origin, request)
    qs = urlencode({"error": message})
    target = f"{frontend_base}/auth/callback?{qs}"
    redirect_resp = RedirectResponse(url=target, status_code=302)
    _clear_oauth_bind_cookie(redirect_resp, settings, request)
    return redirect_resp


@router.get(
    "/oauth/{provider}",
    dependencies=[
        Depends(
            rate_limit(
                "auth_oauth_init", limit=20, window_seconds=60, per_user_if_authenticated=False
            )
        )
    ],
)
async def oauth_login_start(
    provider: AuthProvider,
    request: Request,
    redirect: bool = Query(default=False),
    redirect_to_frontend: bool | None = Query(default=None),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> Any:
    service = AuthService(db, redis_mgr, settings)
    effective_frontend_redirect = bool(redirect_to_frontend)
    frontend_origin = settings.resolve_frontend_origin(request)
    default_cb = (
        settings.GOOGLE_REDIRECT_URI
        if provider == AuthProvider.GOOGLE
        else f"{settings.BACKEND_URL.rstrip('/')}{settings.API_PREFIX}/auth/oauth/{provider.value}/callback"
    )
    cb_path = (
        f"{settings.API_PREFIX}/auth/google/callback"
        if provider == AuthProvider.GOOGLE
        else f"{settings.API_PREFIX}/auth/oauth/{provider.value}/callback"
    )
    callback_uri = settings.resolve_oauth_redirect_uri(
        default_uri=default_cb,
        callback_path=cb_path,
        request=request,
    )
    if redirect and _can_bind_oauth_browser_cookie(request, callback_uri):
        bind_token = generate_opaque_token(24)
        try:
            auth_url = await service.initiate_social_login(
                provider,
                browser_bind_token=bind_token,
                redirect_to_frontend=effective_frontend_redirect,
                frontend_origin=frontend_origin,
                redirect_uri_override=callback_uri,
            )
        except AppException as exc:
            if effective_frontend_redirect:
                return _frontend_oauth_error_redirect(
                    exc.message, settings, frontend_origin=frontend_origin, request=request
                )
            raise
        redirect_resp = RedirectResponse(url=auth_url, status_code=302)
        _set_oauth_bind_cookie(redirect_resp, bind_token, settings, request)
        return redirect_resp

    try:
        auth_url = await service.initiate_social_login(
            provider,
            redirect_to_frontend=effective_frontend_redirect,
            frontend_origin=frontend_origin,
            redirect_uri_override=callback_uri,
        )
    except AppException as exc:
        if redirect and effective_frontend_redirect:
            return _frontend_oauth_error_redirect(
                exc.message, settings, frontend_origin=frontend_origin, request=request
            )
        raise
    if redirect:
        return RedirectResponse(url=auth_url, status_code=302)
    return ok_response(
        {"authorization_url": auth_url, "provider": provider.value},
        message="OAuth authorization URL generated.",
        request=request,
    )


@router.get("/oauth/{provider}/callback")
async def oauth_login_callback(
    provider: AuthProvider,
    request: Request,
    response: Response,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    redirect_to_frontend: bool = Query(default=False),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> Any:
    service = AuthService(db, redis_mgr, settings)
    peeked_redirect, peeked_origin = await service.peek_social_login_context(state)
    should_redirect_frontend = redirect_to_frontend or peeked_redirect
    try:
        result = await service.handle_social_login_callback(
            provider=provider,
            code=code,
            state=state,
            error=error,
            ip_address=_client_ip(request),
            user_agent=request.headers.get("User-Agent"),
            browser_bind_token=request.cookies.get(_OAUTH_BIND_COOKIE),
        )
    except AppException as exc:
        if should_redirect_frontend and (
            exc.code != ErrorCode.OAUTH_STATE_INVALID
            or bool(error)
            or bool(request.cookies.get(_OAUTH_BIND_COOKIE))
        ):
            return _frontend_oauth_error_redirect(
                exc.message, settings, frontend_origin=peeked_origin, request=request
            )
        raise

    if should_redirect_frontend:
        return _frontend_oauth_success_redirect(
            service, result, settings, frontend_origin=peeked_origin, request=request
        )

    _clear_oauth_bind_cookie(response, settings, request)
    if result.requires_2fa:
        service.clear_auth_cookies(response, request=request)
        return {
            "success": True,
            "requires_2fa": True,
            "challenge_id": result.challenge_id,
            "expires_in": result.expires_in,
            "message": "Verification code sent to your registered email.",
            "data": result.model_dump(mode="json"),
            "request_id": get_request_id(request),
        }

    service.set_auth_cookies(response, result, request=request)
    return ok_response(
        result.model_dump(mode="json"),
        message="Social authentication completed.",
        request=request,
    )


# ---------------- Dedicated Google Website Login (OIDC) ----------------


@google_router.get(
    "",
    summary="Get Google OAuth 2.0 / OpenID Connect authorization URL (alias)",
    description="Alias for GET /api/v1/auth/google/login.",
    dependencies=[
        Depends(
            rate_limit(
                "auth_google_init", limit=20, window_seconds=60, per_user_if_authenticated=False
            )
        )
    ],
)
@google_router.get(
    "/login",
    summary="Get Google OAuth 2.0 / OpenID Connect authorization URL",
    description=(
        "Generates a Google authorization URL with PKCE (S256), state, and OpenID Connect nonce. "
        "Set redirect=false to inspect/copy authorization_url in Swagger, or redirect=true in a browser."
    ),
    dependencies=[
        Depends(
            rate_limit(
                "auth_google_init", limit=20, window_seconds=60, per_user_if_authenticated=False
            )
        )
    ],
)
async def google_login_start(
    request: Request,
    redirect: bool = Query(default=False),
    redirect_to_frontend: bool | None = Query(default=None),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> Any:
    service = AuthService(db, redis_mgr, settings)
    effective_frontend_redirect = bool(redirect_to_frontend)
    frontend_origin = settings.resolve_frontend_origin(request)
    callback_uri = settings.resolve_oauth_redirect_uri(
        default_uri=settings.GOOGLE_REDIRECT_URI,
        callback_path=f"{settings.API_PREFIX}/auth/google/callback",
        request=request,
    )
    if redirect and _can_bind_oauth_browser_cookie(request, callback_uri):
        bind_token = generate_opaque_token(24)
        try:
            auth_url = await service.initiate_social_login(
                AuthProvider.GOOGLE,
                browser_bind_token=bind_token,
                redirect_to_frontend=effective_frontend_redirect,
                frontend_origin=frontend_origin,
                redirect_uri_override=callback_uri,
            )
        except AppException as exc:
            if effective_frontend_redirect:
                return _frontend_oauth_error_redirect(
                    exc.message, settings, frontend_origin=frontend_origin, request=request
                )
            raise
        redirect_resp = RedirectResponse(url=auth_url, status_code=302)
        _set_oauth_bind_cookie(redirect_resp, bind_token, settings, request)
        return redirect_resp

    try:
        auth_url = await service.initiate_social_login(
            AuthProvider.GOOGLE,
            redirect_to_frontend=effective_frontend_redirect,
            frontend_origin=frontend_origin,
            redirect_uri_override=callback_uri,
        )
    except AppException as exc:
        if redirect and effective_frontend_redirect:
            return _frontend_oauth_error_redirect(
                exc.message, settings, frontend_origin=frontend_origin, request=request
            )
        raise
    if redirect:
        return RedirectResponse(url=auth_url, status_code=302)
    return ok_response(
        {
            "provider": "google",
            "authorization_url": auth_url,
            "redirect_uri": callback_uri,
            "scopes": ["openid", "email", "profile"],
            "instructions": (
                "Open authorization_url in a browser, complete Google sign-in, then copy the "
                "returned login_code into POST /api/v1/auth/google/exchange-code."
            ),
        },
        message="Google authorization URL generated.",
        request=request,
    )


@google_router.get(
    "/callback",
    summary="Google OAuth 2.0 / OpenID Connect callback",
    description=(
        "Validates single-use state, exchanges authorization code, verifies Google ID token "
        "(signature, issuer, audience, expiry, nonce, email_verified), and issues a short-lived "
        "single-use dev login_code in development so tokens never appear in redirect URLs."
    ),
    dependencies=[
        Depends(
            rate_limit(
                "auth_google_callback", limit=30, window_seconds=60, per_user_if_authenticated=False
            )
        )
    ],
)
async def google_login_callback(
    request: Request,
    response: Response,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    redirect_to_frontend: bool = Query(default=False),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> Any:
    service = AuthService(db, redis_mgr, settings)
    peeked_redirect, peeked_origin = await service.peek_social_login_context(state)
    should_redirect_frontend = redirect_to_frontend or peeked_redirect
    try:
        result = await service.handle_social_login_callback(
            provider=AuthProvider.GOOGLE,
            code=code,
            state=state,
            error=error,
            ip_address=_client_ip(request),
            user_agent=request.headers.get("User-Agent"),
            browser_bind_token=request.cookies.get(_OAUTH_BIND_COOKIE),
        )
    except AppException as exc:
        if should_redirect_frontend and (
            exc.code != ErrorCode.OAUTH_STATE_INVALID
            or bool(error)
            or bool(request.cookies.get(_OAUTH_BIND_COOKIE))
        ):
            return _frontend_oauth_error_redirect(
                exc.message, settings, frontend_origin=peeked_origin, request=request
            )
        raise

    if should_redirect_frontend:
        return _frontend_oauth_success_redirect(
            service, result, settings, frontend_origin=peeked_origin, request=request
        )

    if result.requires_2fa:
        _clear_oauth_bind_cookie(response, settings, request)
        service.clear_auth_cookies(response, request=request)
        return {
            "success": True,
            "requires_2fa": True,
            "challenge_id": result.challenge_id,
            "expires_in": result.expires_in,
            "message": "Verification code sent to your registered email.",
            "data": result.model_dump(mode="json"),
            "request_id": get_request_id(request),
        }

    if not settings.is_production:
        _clear_oauth_bind_cookie(response, settings, request)
        login_code = await service.create_dev_login_code(result)
        return ok_response(
            {
                "login_code": login_code,
                "expires_in_seconds": 120,
                "user": result.user.model_dump(mode="json") if result.user else None,
                "next_step": "Submit login_code to POST /api/v1/auth/google/exchange-code in Swagger UI.",
            },
            message="Google login succeeded. Exchange login_code for your Socialsphere token.",
            request=request,
        )

    _clear_oauth_bind_cookie(response, settings, request)
    service.set_auth_cookies(response, result, request=request)
    return ok_response(
        {
            "is_authenticated": True,
            "user": result.user.model_dump(mode="json") if result.user else None,
        },
        message="Google authentication completed.",
        request=request,
    )


@google_router.get(
    "/reauth",
    summary="Initiate Google reauthentication for sensitive security actions",
    description=(
        "Generates a Google OIDC reauthentication URL (with max_age=0) bound to the authenticated "
        "user and session for confirming Two-Step Verification changes on Google OAuth accounts."
    ),
    dependencies=[
        Depends(rate_limit("auth_google_reauth", limit=15, window_seconds=60))
    ],
)
async def google_reauth_start(
    request: Request,
    redirect: bool = Query(default=False),
    user: dict[str, Any] = Depends(require_authenticated_user),
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> Any:
    service = AuthService(db, redis_mgr, settings)
    session_id = str(getattr(request.state, "session_id", ""))
    frontend_origin = settings.resolve_frontend_origin(request)
    callback_uri = settings.resolve_oauth_redirect_uri(
        default_uri=settings.GOOGLE_REDIRECT_URI,
        callback_path=f"{settings.API_PREFIX}/auth/google/callback",
        request=request,
    )
    if redirect and _can_bind_oauth_browser_cookie(request, callback_uri):
        bind_token = generate_opaque_token(24)
        auth_url = await service.initiate_google_reauth(
            user=user,
            session_id=session_id,
            browser_bind_token=bind_token,
            frontend_origin=frontend_origin,
            redirect_uri_override=callback_uri,
        )
        redirect_resp = RedirectResponse(url=auth_url, status_code=302)
        _set_oauth_bind_cookie(redirect_resp, bind_token, settings, request)
        return redirect_resp

    auth_url = await service.initiate_google_reauth(
        user=user,
        session_id=session_id,
        frontend_origin=frontend_origin,
        redirect_uri_override=callback_uri,
    )
    if redirect:
        return RedirectResponse(url=auth_url, status_code=302)
    return ok_response(
        {"authorization_url": auth_url, "provider": "google"},
        message="Google reauthentication URL generated.",
        request=request,
    )


@google_router.post(
    "/exchange-code",
    summary="Exchange single-use Google dev login_code for Socialsphere JWT (development only)",
    description=(
        "Development-only Swagger helper that consumes a single-use login_code returned by "
        "/api/v1/auth/google/callback and returns your Socialsphere access token."
    ),
    dependencies=[
        Depends(
            rate_limit(
                "auth_google_exchange", limit=20, window_seconds=60, per_user_if_authenticated=False
            )
        )
    ],
)
async def google_exchange_dev_login_code(
    payload: GoogleLoginCodeExchangeRequest,
    request: Request,
    response: Response,
    db: AsyncDatabase = Depends(get_db),
    redis_mgr: RedisManager = Depends(get_redis),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    if settings.is_production:
        raise UnauthorizedException(
            message="Development login code exchange is disabled in production.",
            code=ErrorCode.FORBIDDEN,
        )
    service = AuthService(db, redis_mgr, settings)
    result = await service.exchange_dev_login_code(payload.login_code)
    service.set_auth_cookies(response, result, request=request)
    return ok_response(
        result.model_dump(mode="json"),
        message="Socialsphere session tokens issued from login code.",
        request=request,
    )
