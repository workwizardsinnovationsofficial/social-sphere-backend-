from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.core.config import get_settings
from app.core.constants import ErrorCode


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Apply strict security headers to every HTTP response."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        settings = get_settings()

        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        response.headers["X-XSS-Protection"] = "0"

        if request.url.path.startswith(settings.API_PREFIX):
            response.headers["Cache-Control"] = "no-store"

        if settings.is_production:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        return response


class RequestSizeLimitMiddleware(BaseHTTPMiddleware):
    """Reject oversized HTTP request payloads before reading full body into memory."""

    def __init__(
        self,
        app,
        max_body_bytes: int = 10 * 1024 * 1024,
        path_limits: dict[str, int] | None = None,
    ) -> None:
        super().__init__(app)
        self.max_body_bytes = max_body_bytes
        self.path_limits = path_limits or {}

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        limit = self.max_body_bytes
        req_path = request.url.path
        for prefix, custom_limit in self.path_limits.items():
            if req_path.startswith(prefix):
                limit = max(limit, custom_limit)
                break

        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                size = int(content_length)
            except ValueError:
                size = limit + 1
            if size > limit:
                request_id = getattr(request.state, "request_id", None)
                return JSONResponse(
                    status_code=413,
                    content={
                        "success": False,
                        "error": {
                            "code": ErrorCode.VALIDATION_ERROR,
                            "message": "Request payload exceeds maximum allowed size.",
                            "details": {"max_bytes": limit},
                        },
                        "request_id": request_id,
                    },
                )
        return await call_next(request)
