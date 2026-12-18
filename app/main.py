import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.api.v1.router import api_v1_router
from app.core.config import Settings, detect_duplicate_env_keys, get_settings
from app.core.database import ensure_indexes, get_db_manager
from app.core.logging import configure_logging, get_logger
from app.core.redis import get_redis_manager
from app.middleware.error_handler import register_exception_handlers
from app.middleware.request_id import RequestContextMiddleware
from app.middleware.security_headers import RequestSizeLimitMiddleware, SecurityHeadersMiddleware

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging()
    db_mgr = get_db_manager()
    redis_mgr = get_redis_manager()

    db = await db_mgr.connect_async()
    await ensure_indexes(db)
    await redis_mgr.ping_async()

    duplicate_keys = detect_duplicate_env_keys()
    if duplicate_keys:
        logger.warning("duplicate_env_keys_detected", keys=duplicate_keys)
    google_ok, google_issue = settings.validate_google_oauth_config()
    if not google_ok:
        logger.warning("google_oauth_configuration_incomplete", reason=google_issue)
    frontend_ok, frontend_issue = settings.validate_frontend_url()
    if not frontend_ok:
        logger.warning("frontend_url_configuration_issue", reason=frontend_issue)

    logger.info(
        "application_started",
        app_name=settings.APP_NAME,
        env=settings.APP_ENV,
        database=settings.active_database_name,
        integrations=settings.integration_status,
    )

    analytics_bg_task: asyncio.Task[None] | None = None
    publishing_bg_task: asyncio.Task[None] | None = None
    if not settings.is_test:
        async def _publishing_fallback_loop() -> None:
            await asyncio.sleep(3)
            while True:
                try:
                    sched_hb = await redis_mgr.get_async_client().get("worker:scheduler:heartbeat")
                    celery_hb = await redis_mgr.get_async_client().get("worker:celery:heartbeat")
                    if not sched_hb and not celery_hb:
                        from app.workers.scheduled_tasks import (
                            process_due_scheduled_posts,
                            reconcile_outbox_and_stale_jobs,
                            verify_processing_publications,
                        )

                        await asyncio.to_thread(process_due_scheduled_posts)
                        await asyncio.to_thread(verify_processing_publications)
                        await asyncio.to_thread(reconcile_outbox_and_stale_jobs)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("publishing_fallback_loop_error", error=str(exc)[:200])
                await asyncio.sleep(5)

        publishing_bg_task = asyncio.create_task(_publishing_fallback_loop())

    if not settings.is_test and settings.FEATURE_FLAGS.get("analytics_sync", True):
        async def _analytics_fallback_loop() -> None:
            interval = max(60, int(getattr(settings, "ANALYTICS_SYNC_INTERVAL_SECONDS", 900)))
            await asyncio.sleep(30)
            while True:
                try:
                    heartbeat = await redis_mgr.get_async_client().get("worker:scheduler:heartbeat")
                    if not heartbeat:
                        from app.workers.scheduled_tasks import sync_recent_analytics

                        await asyncio.to_thread(sync_recent_analytics)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("analytics_fallback_loop_error", error=str(exc)[:200])
                await asyncio.sleep(interval)

        analytics_bg_task = asyncio.create_task(_analytics_fallback_loop())

    try:
        yield
    finally:
        if publishing_bg_task is not None:
            publishing_bg_task.cancel()
            with suppress(asyncio.CancelledError):
                await publishing_bg_task
        if analytics_bg_task is not None:
            analytics_bg_task.cancel()
            with suppress(asyncio.CancelledError):
                await analytics_bg_task
        await redis_mgr.close_async()
        await db_mgr.close_async()
        logger.info("application_stopped")


def create_app(custom_settings: Settings | None = None) -> FastAPI:
    settings = custom_settings or get_settings()
    configure_logging()

    docs_url = "/docs" if settings.docs_enabled else None
    redoc_url = "/redoc" if settings.docs_enabled else None
    openapi_url = "/openapi.json" if settings.docs_enabled else None

    openapi_tags = [
        {"name": "Health", "description": "Minimal liveness and readiness probes."},
        {
            "name": "Authentication",
            "description": "Registration, login, refresh, email verification, and password reset.",
        },
        {
            "name": "Users",
            "description": "Authenticated user profile, activity, data export, and account deletion.",
        },
        {
            "name": "Google Login",
            "description": "Google OAuth 2.0 / OpenID Connect website login and dev code exchange.",
        },
        {
            "name": "Social Connections",
            "description": "Social publishing account connections and provider availability.",
        },
        {"name": "YouTube", "description": "YouTube channel OAuth connection and status."},
        {"name": "X", "description": "X (Twitter) OAuth 2.0 PKCE connection and status."},
        {
            "name": "Pinterest",
            "description": "Pinterest API v5 integration (pending trial access approval).",
        },
        {
            "name": "Telegram",
            "description": "Telegram Bot API destination ownership verification and publishing.",
        },
        {
            "name": "Integration Diagnostics",
            "description": "Platform health checks, readiness verification, and admin diagnostics.",
        },
        {
            "name": "Media",
            "description": "Cloudflare R2 presigned uploads, validation, and media library.",
        },
        {
            "name": "Posts",
            "description": "Drafts, AI generation, previews, validation, publish confirmation, and scheduling.",
        },
        {
            "name": "Publishing",
            "description": "Live SSE status streams and publishing attempt telemetry.",
        },
        {"name": "Jobs", "description": "Background publishing job status and attempt tracking."},
        {
            "name": "Settings",
            "description": "User timezone, language, and notification preferences.",
        },
    ]

    app = FastAPI(
        title=f"{settings.APP_NAME} API",
        version="1.0.0",
        description=(
            "Socialsphere multi-social media management backend. Authorize protected endpoints "
            "using a valid Socialsphere JWT Bearer token."
        ),
        openapi_tags=openapi_tags,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
        swagger_ui_parameters={"persistAuthorization": True},
        lifespan=lifespan,
    )

    # Middlewares (outermost added last)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.ALLOWED_ORIGINS,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            settings.CSRF_HEADER_NAME,
            "X-Request-ID",
        ],
        expose_headers=["X-Request-ID"],
    )
    if settings.ALLOWED_HOSTS:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.ALLOWED_HOSTS)

    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(
        RequestSizeLimitMiddleware,
        max_body_bytes=10 * 1024 * 1024,
        path_limits={f"{settings.API_PREFIX}/media/upload": 105 * 1024 * 1024},
    )
    app.add_middleware(RequestContextMiddleware)

    register_exception_handlers(app)

    @app.get("/health", tags=["Health"], summary="Minimal health check")
    @app.get("/health/live", tags=["Health"], summary="Liveness check")
    async def liveness() -> dict[str, Any]:
        return {"status": "ok"}

    @app.get("/health/ready", tags=["Health"])
    async def readiness(request: Request) -> JSONResponse:
        db_mgr = get_db_manager()
        redis_mgr = get_redis_manager()
        try:
            db = db_mgr.get_async_db()
            await db.command("ping")
            await redis_mgr.ping_async()
            return JSONResponse(status_code=200, content={"status": "ready"})
        except Exception:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "unavailable",
                    "request_id": getattr(request.state, "request_id", None),
                },
            )

    app.include_router(api_v1_router, prefix=settings.API_PREFIX)
    return app


app = create_app()
