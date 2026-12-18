from typing import Any

from app.core.constants import ErrorCode


class AppException(Exception):
    """Base application exception mapped to standardized JSON error responses."""

    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        details: Any = None,
        extra_error_fields: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details
        self.extra_error_fields = extra_error_fields or {}
        self.headers = headers


class UnauthorizedException(AppException):
    def __init__(
        self,
        message: str = "Authentication required",
        code: str = ErrorCode.UNAUTHORIZED,
        details: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(
            status_code=401,
            code=code,
            message=message,
            details=details,
            headers=headers,
        )


class ForbiddenException(AppException):
    def __init__(
        self,
        message: str = "You do not have permission to perform this action",
        code: str = ErrorCode.FORBIDDEN,
        details: Any = None,
    ) -> None:
        super().__init__(status_code=403, code=code, message=message, details=details)


class EmailNotVerifiedException(AppException):
    def __init__(
        self,
        message: str = (
            "Please verify your email address to connect social media accounts, create posts and publish content."
        ),
    ) -> None:
        super().__init__(
            status_code=403,
            code=ErrorCode.EMAIL_NOT_VERIFIED,
            message=message,
            details=None,
            extra_error_fields={
                "show_verification_popup": True,
                "popup_title": "Verify your email address",
                "popup_actions": ["Send Verification Email", "Cancel"],
            },
        )


class NotFoundException(AppException):
    def __init__(
        self,
        message: str = "Resource not found",
        code: str = ErrorCode.RESOURCE_NOT_FOUND,
        details: Any = None,
    ) -> None:
        super().__init__(status_code=404, code=code, message=message, details=details)


class ConflictException(AppException):
    def __init__(
        self,
        message: str = "Resource conflict",
        code: str = ErrorCode.CONFLICT,
        details: Any = None,
    ) -> None:
        super().__init__(status_code=409, code=code, message=message, details=details)


class VersionConflictException(AppException):
    def __init__(
        self,
        message: str = "Draft version mismatch. Refresh the latest draft before editing or publishing.",
        details: Any = None,
    ) -> None:
        super().__init__(
            status_code=409,
            code=ErrorCode.VERSION_CONFLICT,
            message=message,
            details=details,
        )


class ValidationException(AppException):
    def __init__(
        self,
        message: str = "Validation failed",
        code: str = ErrorCode.VALIDATION_ERROR,
        details: Any = None,
    ) -> None:
        super().__init__(status_code=422, code=code, message=message, details=details)


class RateLimitException(AppException):
    def __init__(
        self,
        message: str = "Too many requests. Please try again later.",
        retry_after: int | None = None,
    ) -> None:
        headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
        super().__init__(
            status_code=429,
            code=ErrorCode.RATE_LIMITED,
            message=message,
            details={"retry_after": retry_after} if retry_after is not None else None,
            headers=headers,
        )


class UnsupportedFeatureException(AppException):
    def __init__(
        self,
        message: str = "This operation is not supported by the target platform",
        details: Any = None,
    ) -> None:
        super().__init__(
            status_code=400,
            code=ErrorCode.UNSUPPORTED_OPERATION,
            message=message,
            details=details,
        )


class QuotaExceededException(AppException):
    def __init__(
        self,
        message: str = "Usage quota exceeded",
        details: Any = None,
    ) -> None:
        super().__init__(
            status_code=429,
            code=ErrorCode.QUOTA_EXCEEDED,
            message=message,
            details=details,
        )


class ExternalProviderException(AppException):
    def __init__(
        self,
        message: str = "External provider request failed",
        code: str = ErrorCode.PROVIDER_ERROR,
        status_code: int = 502,
        details: Any = None,
    ) -> None:
        super().__init__(
            status_code=status_code,
            code=code,
            message=message,
            details=details,
        )
