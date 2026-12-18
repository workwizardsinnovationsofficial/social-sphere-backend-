from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.core.config import get_settings
from app.core.constants import ErrorCode
from app.core.exceptions import AppException
from app.core.logging import get_logger

logger = get_logger(__name__)


def _build_error_payload(
    *,
    code: str,
    message: str,
    details: Any = None,
    extra_error_fields: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    error_obj: dict[str, Any] = {
        "code": code,
        "message": message,
        "details": details,
    }
    if extra_error_fields:
        error_obj.update(extra_error_fields)
    return {
        "success": False,
        "error": error_obj,
        "request_id": request_id,
    }


def register_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppException)
    async def handle_app_exception(request: Request, exc: AppException) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        if exc.status_code >= 500:
            logger.error(
                "app_exception", code=exc.code, message=exc.message, status=exc.status_code
            )
        return JSONResponse(
            status_code=exc.status_code,
            content=_build_error_payload(
                code=exc.code,
                message=exc.message,
                details=exc.details,
                extra_error_fields=exc.extra_error_fields,
                request_id=request_id,
            ),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        cleaned_errors = []
        for err in exc.errors():
            cleaned_errors.append(
                {
                    "loc": [str(part) for part in err.get("loc", [])],
                    "msg": err.get("msg", "Invalid value"),
                    "type": err.get("type", "value_error"),
                }
            )
        return JSONResponse(
            status_code=422,
            content=_build_error_payload(
                code=ErrorCode.VALIDATION_ERROR,
                message="Request validation failed.",
                details=cleaned_errors,
                request_id=request_id,
            ),
        )

    @app.exception_handler(HTTPException)
    async def handle_http_exception(request: Request, exc: HTTPException) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        code = ErrorCode.UNAUTHORIZED if exc.status_code == 401 else ErrorCode.FORBIDDEN
        if exc.status_code == 404:
            code = ErrorCode.RESOURCE_NOT_FOUND
        elif exc.status_code == 405:
            code = ErrorCode.VALIDATION_ERROR
        elif exc.status_code >= 500:
            code = ErrorCode.INTERNAL_ERROR

        message = exc.detail if isinstance(exc.detail, str) else "Request failed"
        return JSONResponse(
            status_code=exc.status_code,
            content=_build_error_payload(
                code=code,
                message=message,
                details=None,
                request_id=request_id,
            ),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_exception(request: Request, exc: Exception) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        settings = get_settings()
        logger.exception("unhandled_exception", error_type=type(exc).__name__)
        details = str(exc) if settings.DEBUG and not settings.is_production else None
        return JSONResponse(
            status_code=500,
            content=_build_error_payload(
                code=ErrorCode.INTERNAL_ERROR,
                message="An unexpected internal error occurred.",
                details=details,
                request_id=request_id,
            ),
        )
