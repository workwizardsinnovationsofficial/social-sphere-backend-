from datetime import datetime
from typing import Any, Literal

from pydantic import ConfigDict, EmailStr, Field, field_validator, model_validator

from app.enums.user import AuthProvider, UserRole, UserStatus
from app.schemas.common import ISTResponseModel, StrictRequestSchema
from app.utils.time import DEFAULT_TIMEZONE


class UserPublic(ISTResponseModel):
    id: str
    name: str
    email: EmailStr
    role: UserRole
    status: UserStatus
    is_verified: bool
    verified_at: datetime | None = None
    last_login_at: datetime | None = None
    avatar_url: str | None = None
    avatar_preset: str | None = None
    cover_theme: str | None = None
    handle: str | None = None
    brand_name: str | None = None
    industry: str | None = None
    country: str | None = None
    city: str | None = None
    website: str | None = None
    brand_description: str | None = None
    phone: str | None = None
    timezone: str = DEFAULT_TIMEZONE
    language: str = "en"
    two_factor_enabled: bool = False
    two_factor_method: str = "email"
    two_factor_enabled_at: datetime | None = None
    two_factor_updated_at: datetime | None = None
    password_changed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class RegisterRequest(StrictRequestSchema):
    name: str = Field(min_length=2, max_length=100)
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)
    timezone: str = Field(default=DEFAULT_TIMEZONE, max_length=64)
    language: str = Field(default="en", max_length=16)

    @field_validator("email", mode="before")
    @classmethod
    def _normalize_email_input(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value


class LoginRequest(StrictRequestSchema):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={
            "example": {
                "email": "creator@socialsphere.com",
                "password": "StrongPassword#2026",
            }
        },
    )

    email: EmailStr
    password: str = Field(min_length=1, max_length=256)


class RefreshRequest(StrictRequestSchema):
    refresh_token: str | None = Field(default=None, min_length=16, max_length=512)


class VerifyEmailRequest(StrictRequestSchema):
    token: str = Field(min_length=16, max_length=512)


class ForgotPasswordRequest(StrictRequestSchema):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={"example": {"email": "creator@socialsphere.com"}},
    )

    email: EmailStr

    @field_validator("email", mode="before")
    @classmethod
    def _normalize_email_input(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value


class VerifyPasswordResetOtpRequest(StrictRequestSchema):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={
            "example": {
                "challenge_id": "chg_example_token_value",
                "otp": "482910",
            }
        },
    )

    challenge_id: str = Field(min_length=16, max_length=256)
    otp: str = Field(pattern=r"^\d{6}$", description="6-digit numeric verification code")


class ResetPasswordRequest(StrictRequestSchema):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={
            "example": {
                "token": "single_use_reset_authorization_token",
                "new_password": "MyNewStrongPassword#2026",
                "confirm_password": "MyNewStrongPassword#2026",
            }
        },
    )

    token: str = Field(min_length=16, max_length=512)
    new_password: str = Field(min_length=12, max_length=256)
    confirm_password: str | None = Field(default=None, min_length=12, max_length=256)

    @model_validator(mode="after")
    def _check_passwords_match(self) -> "ResetPasswordRequest":
        if self.confirm_password is not None and self.new_password != self.confirm_password:
            raise ValueError("New password and confirm password do not match.")
        return self


class ChangePasswordRequest(StrictRequestSchema):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


class Verify2faLoginRequest(StrictRequestSchema):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={
            "example": {
                "challenge_id": "secure_temporary_challenge",
                "otp": "123456",
            }
        },
    )

    challenge_id: str = Field(min_length=16, max_length=256)
    otp: str = Field(pattern=r"^\d{6}$", description="6-digit numeric verification code")


class ResendOtpRequest(StrictRequestSchema):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={"example": {"challenge_id": "secure_temporary_challenge"}},
    )

    challenge_id: str = Field(min_length=16, max_length=256)


class TwoFactorActionRequest(StrictRequestSchema):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={
            "example": {
                "password": "CurrentStrongPassword#2026",
            }
        },
    )

    password: str | None = Field(default=None, min_length=1, max_length=256)
    reauth_token: str | None = Field(default=None, min_length=16, max_length=512)


class TwoFactorVerifyRequest(StrictRequestSchema):
    model_config = ConfigDict(
        extra="forbid",
        str_strip_whitespace=True,
        json_schema_extra={
            "example": {
                "challenge_id": "secure_temporary_challenge",
                "otp": "123456",
            }
        },
    )

    challenge_id: str = Field(min_length=16, max_length=256)
    otp: str = Field(pattern=r"^\d{6}$", description="6-digit numeric verification code")


class TwoFactorStatusOut(ISTResponseModel):
    two_factor_enabled: bool = False
    two_factor_method: str = "email"
    masked_email: str
    email_verified: bool
    has_password: bool
    auth_providers: list[str] = Field(default_factory=list)
    two_factor_enabled_at: datetime | None = None
    two_factor_updated_at: datetime | None = None
    password_changed_at: datetime | None = None


class OtpChallengeOut(ISTResponseModel):
    sent: bool = True
    challenge_id: str
    masked_email: str
    expires_in: int = 300
    resend_after: int = 60
    method: str = "email"


class LinkEmailCompleteRequest(StrictRequestSchema):
    email: EmailStr


class GoogleLoginCodeExchangeRequest(StrictRequestSchema):
    login_code: str = Field(min_length=16, max_length=256)


class AuthSessionResult(ISTResponseModel):
    is_authenticated: bool
    is_verified: bool
    verification_required: bool
    show_verification_popup: bool
    requires_2fa: bool = False
    challenge_id: str | None = None
    reauth_token: str | None = None
    masked_email: str | None = None
    resend_after: int | None = None
    method: str | None = None
    user: UserPublic | None = None
    access_token: str | None = None
    refresh_token: str | None = None
    token_type: Literal["bearer"] = "bearer"  # noqa: S105
    expires_in: int | None = None
    csrf_token: str | None = None
    requires_email_completion: bool = False


class SessionInfo(ISTResponseModel):
    id: str
    user_agent: str | None = None
    ip_address: str | None = None
    auth_provider: AuthProvider = AuthProvider.LOCAL
    is_current: bool = False
    created_at: datetime
    last_used_at: datetime
    expires_at: datetime
