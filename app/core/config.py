import json
import re
import secrets
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from cryptography.fernet import Fernet
from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[2]
ENV_FILE_PATH = BASE_DIR / ".env"

_INSECURE_PLACEHOLDERS = frozenset(
    {
        "",
        "secret",
        "changeme",
        "default",
        "replace-me",
        "replace_me",
        "your-secret-key",
        "dev-secret",
        "your_actual_new_secret",
        "your_actual_secret",
    }
)

_PLACEHOLDER_MARKERS = (
    "your_actual",
    "actual_client",
    "replace_with",
    "replace-with",
    "your-client",
)

_VALID_HOST_RE = re.compile(r"^(localhost|[a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])$")


def is_placeholder_value(value: str | None) -> bool:
    """Return True if a credential is empty or uses a known placeholder pattern."""
    if value is None:
        return True
    cleaned = value.strip()
    lower = cleaned.lower()
    if lower in _INSECURE_PLACEHOLDERS:
        return True
    return any(marker in lower for marker in _PLACEHOLDER_MARKERS)


def validate_redirect_uri(
    uri: str,
    *,
    field_name: str = "redirect_uri",
    is_production: bool = False,
) -> str:
    """Validate an OAuth redirect URI before initiating authorization or token exchange."""
    if not uri or any(ch.isspace() for ch in uri):
        raise ValueError(f"{field_name} is missing or contains whitespace.")
    lower = uri.lower()
    if any(marker in lower for marker in _PLACEHOLDER_MARKERS):
        raise ValueError(f"{field_name} contains unreplaced placeholder text.")
    parsed = urlparse(uri)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"{field_name} must use http or https scheme.")
    if is_production and parsed.scheme != "https":
        raise ValueError(f"{field_name} must use https in production.")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError(f"{field_name} must include a valid hostname.")
    if "_" in parsed.hostname or not _VALID_HOST_RE.match(parsed.hostname):
        raise ValueError(f"{field_name} contains an invalid hostname.")
    if parsed.fragment:
        raise ValueError(f"{field_name} must not contain a URL fragment.")
    return uri


def detect_duplicate_env_keys(env_path: Path | None = None) -> list[str]:
    """Return sorted duplicate variable names in an .env file without exposing values."""
    path = env_path or ENV_FILE_PATH
    if not path.is_file():
        return []
    seen: dict[str, int] = {}
    for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key = line.split("=", 1)[0].strip()
        if key:
            seen[key] = seen.get(key, 0) + 1
    return sorted(k for k, count in seen.items() if count > 1)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILE_PATH,
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    APP_NAME: str = "Socialsphere"
    APP_ENV: str = "development"
    DEBUG: bool = False
    API_PREFIX: str = "/api/v1"
    DEFAULT_TIMEZONE: str = Field(
        default="Asia/Kolkata",
        validation_alias=AliasChoices("DEFAULT_TIMEZONE", "APP_TIMEZONE"),
    )

    # URLs & CORS
    FRONTEND_URL: str = "http://localhost:3000"
    BACKEND_URL: str = "http://localhost:8000"
    ALLOWED_ORIGINS: list[str] = Field(
        default_factory=lambda: [
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
            "https://knora.in",
            "https://www.knora.in",
            "https://api.knora.in",
        ]
    )
    ALLOWED_HOSTS: list[str] = Field(
        default_factory=lambda: [
            "localhost",
            "127.0.0.1",
            "testserver",
            "knora.in",
            "www.knora.in",
            "api.knora.in",
        ]
    )

    # MongoDB
    MONGODB_URL: str = "mongodb://127.0.0.1:27017"
    MONGODB_DATABASE: str = Field(
        default="socialsphere",
        validation_alias=AliasChoices("MONGODB_DATABASE", "MONGODB_DB_NAME"),
    )
    MONGODB_TEST_DATABASE: str = "socialhub_test"
    MONGODB_MIN_POOL_SIZE: int = 5
    MONGODB_MAX_POOL_SIZE: int = 50

    # Redis & Celery
    REDIS_URL: str = "redis://127.0.0.1:6379/0"
    CELERY_BROKER_URL: str = "redis://127.0.0.1:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://127.0.0.1:6379/2"
    CELERY_TASK_ALWAYS_EAGER: bool = False

    # Security & JWT
    JWT_SECRET: str = ""
    JWT_ALGORITHM: str = "HS256"
    JWT_ISSUER: str = "socialhub-api"
    JWT_AUDIENCE: str = "socialhub-client"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # Encryption
    TOKEN_ENCRYPTION_KEY: str = ""
    TOKEN_ENCRYPTION_PREVIOUS_KEYS: str = ""

    # Cookies & CSRF
    COOKIE_SECURE: bool = False
    COOKIE_SAMESITE: str = "lax"
    COOKIE_DOMAIN: str | None = None
    ACCESS_COOKIE_NAME: str = "sh_access_token"
    REFRESH_COOKIE_NAME: str = "sh_refresh_token"
    CSRF_COOKIE_NAME: str = "sh_csrf_token"
    CSRF_HEADER_NAME: str = "X-CSRF-Token"

    # Verification, OTP, 2FA & Password Reset
    EMAIL_VERIFICATION_EXPIRE_MINUTES: int = 60
    PASSWORD_RESET_EXPIRE_MINUTES: int = 15
    PASSWORD_RESET_TOKEN_EXPIRE_MINUTES: int = 10
    VERIFICATION_RESEND_COOLDOWN_SECONDS: int = 60
    VERIFICATION_DAILY_LIMIT: int = 5
    OTP_SECRET: str = ""
    OTP_EXPIRE_MINUTES: int = 5
    OTP_MAX_ATTEMPTS: int = 5
    OTP_RESEND_COOLDOWN_SECONDS: int = 60
    OTP_MAX_RESENDS_PER_CHALLENGE: int = 5
    OTP_DAILY_LIMIT: int = 15

    # OAuth Providers
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    GOOGLE_REDIRECT_URI: str = "http://localhost:8000/api/v1/auth/google/callback"

    FACEBOOK_APP_ID: str = Field(
        default="",
        validation_alias=AliasChoices("FACEBOOK_APP_ID", "FACEBOOK_CLIENT_ID"),
    )
    FACEBOOK_APP_SECRET: str = Field(
        default="",
        validation_alias=AliasChoices("FACEBOOK_APP_SECRET", "FACEBOOK_CLIENT_SECRET"),
    )
    FACEBOOK_CONFIG_ID: str = ""
    FACEBOOK_REDIRECT_URI: str = "http://localhost:8000/api/v1/connections/facebook/callback"

    INSTAGRAM_APP_ID: str = Field(
        default="",
        validation_alias=AliasChoices("INSTAGRAM_APP_ID", "INSTAGRAM_CLIENT_ID"),
    )
    INSTAGRAM_APP_SECRET: str = Field(
        default="",
        validation_alias=AliasChoices("INSTAGRAM_APP_SECRET", "INSTAGRAM_CLIENT_SECRET"),
    )
    INSTAGRAM_CONFIG_ID: str = ""
    INSTAGRAM_REDIRECT_URI: str = "http://localhost:8000/api/v1/connections/instagram/callback"
    META_GRAPH_VERSION: str = "v22.0"

    LINKEDIN_CLIENT_ID: str = ""
    LINKEDIN_CLIENT_SECRET: str = ""
    LINKEDIN_REDIRECT_URI: str = "http://localhost:8000/api/v1/connections/linkedin/callback"
    LINKEDIN_API_VERSION: str = "202601"
    LINKEDIN_ENABLE_ORG_SCOPES: bool = False
    LINKEDIN_ENABLE_MEMBER_ANALYTICS: bool = False
    LINKEDIN_ENABLE_MEMBER_READ: bool = False

    X_CLIENT_ID: str = ""
    X_CLIENT_SECRET: str = ""
    X_REDIRECT_URI: str = "http://localhost:8000/api/v1/connections/x/callback"

    YOUTUBE_CLIENT_ID: str = ""
    YOUTUBE_CLIENT_SECRET: str = ""
    YOUTUBE_REDIRECT_URI: str = "http://localhost:8000/api/v1/connections/youtube/callback"

    PINTEREST_CLIENT_ID: str = ""
    PINTEREST_CLIENT_SECRET: str = ""
    PINTEREST_REDIRECT_URI: str = "http://localhost:8000/api/v1/connections/pinterest/callback"
    PINTEREST_ENABLED: bool = False

    WHATSAPP_APP_ID: str = Field(
        default="",
        validation_alias=AliasChoices("WHATSAPP_APP_ID", "WHATSAPP_CLIENT_ID"),
    )
    WHATSAPP_APP_SECRET: str = Field(
        default="",
        validation_alias=AliasChoices("WHATSAPP_APP_SECRET", "WHATSAPP_CLIENT_SECRET"),
    )
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_BUSINESS_ACCOUNT_ID: str = ""
    WHATSAPP_ACCESS_TOKEN: str = ""
    WHATSAPP_CONFIG_ID: str = ""
    WHATSAPP_WEBHOOK_VERIFY_TOKEN: str = ""
    WHATSAPP_REDIRECT_URI: str = "http://localhost:8000/api/v1/connections/whatsapp/callback"

    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_BOT_USERNAME: str = ""
    TELEGRAM_BOT_ID: str = ""
    TELEGRAM_CHAT_ID: str = ""
    TELEGRAM_API_BASE_URL: str = "https://api.telegram.org"
    TELEGRAM_WEBHOOK_SECRET: str = ""

    # Cloudflare R2
    R2_ACCOUNT_ID: str = ""
    R2_ACCESS_KEY: str = Field(
        default="",
        validation_alias=AliasChoices("R2_ACCESS_KEY", "R2_ACCESS_KEY_ID"),
    )
    R2_SECRET_KEY: str = Field(
        default="",
        validation_alias=AliasChoices("R2_SECRET_KEY", "R2_SECRET_ACCESS_KEY"),
    )
    R2_BUCKET: str = Field(
        default="socialsphere-media",
        validation_alias=AliasChoices("R2_BUCKET", "R2_BUCKET_NAME"),
    )
    R2_ENDPOINT_URL: str = ""
    R2_PRESIGN_UPLOAD_EXPIRE_SECONDS: int = 900
    R2_PRESIGN_DOWNLOAD_EXPIRE_SECONDS: int = 3600
    MAX_USER_STORAGE_MB: int = 2048

    # Email (Gmail SMTP / STARTTLS)
    EMAIL_PROVIDER: str = "smtp"
    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_USE_TLS: bool = True
    EMAIL_FROM: str = ""
    EMAIL_FROM_NAME: str = "Socialsphere"

    # AI
    AI_PROVIDER: str = "gemini"
    AI_GENERATION_ENABLED: bool = True
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-4-hydrogen"
    GEMINI_API_BASE_URL: str = "https://generativelanguage.googleapis.com/v1beta"
    GEMINI_THINKING_LEVEL: str = "low"
    OPENAI_API_KEY: str = ""
    AI_MODEL: str = "gemini-4-hydrogen"
    AI_BASE_URL: str = ""
    AI_TIMEOUT_SECONDS: int = 90
    AI_DAILY_GENERATION_LIMIT: int = 100

    # Media Limits
    MAX_IMAGE_SIZE_MB: int = 20
    MAX_VIDEO_SIZE_MB: int = 500
    MAX_DOCUMENT_SIZE_MB: int = 100
    MAX_AUDIO_SIZE_MB: int = 16
    FFMPEG_PATH: str = "ffmpeg"
    FFPROBE_PATH: str = "ffprobe"

    # Rate Limiting & Quotas
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_DEFAULT_PER_MINUTE: int = 120
    RATE_LIMIT_AUTH_PER_MINUTE: int = 15

    # Logging, Docs & Feature Flags
    LOG_LEVEL: str = "INFO"
    ENABLE_API_DOCS: bool = True
    ADMIN_BOOTSTRAP_EMAIL: str = ""
    ANALYTICS_SYNC_INTERVAL_SECONDS: int = 900
    ANALYTICS_SYNC_LOOKBACK_DAYS: int = 30
    FEATURE_FLAGS: dict[str, bool] = Field(
        default_factory=lambda: {
            "ai_generation": True,
            "scheduled_publishing": True,
            "analytics_sync": True,
            "whatsapp_publishing": True,
        }
    )

    @field_validator("ALLOWED_ORIGINS", "ALLOWED_HOSTS", mode="before")
    @classmethod
    def _parse_list(cls, value: Any) -> list[str]:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return []
            if stripped.startswith("["):
                return list(json.loads(stripped))
            return [item.strip() for item in stripped.split(",") if item.strip()]
        return list(value)

    @field_validator("FEATURE_FLAGS", mode="before")
    @classmethod
    def _parse_flags(cls, value: Any) -> dict[str, bool]:
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return {}
            return dict(json.loads(stripped))
        return dict(value)

    @field_validator("COOKIE_DOMAIN", mode="before")
    @classmethod
    def _empty_to_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator(
        "GOOGLE_CLIENT_ID",
        "GOOGLE_CLIENT_SECRET",
        "GOOGLE_REDIRECT_URI",
        "FACEBOOK_APP_ID",
        "FACEBOOK_APP_SECRET",
        "FACEBOOK_CONFIG_ID",
        "FACEBOOK_REDIRECT_URI",
        "INSTAGRAM_APP_ID",
        "INSTAGRAM_APP_SECRET",
        "INSTAGRAM_CONFIG_ID",
        "INSTAGRAM_REDIRECT_URI",
        "LINKEDIN_CLIENT_ID",
        "LINKEDIN_CLIENT_SECRET",
        "LINKEDIN_REDIRECT_URI",
        "LINKEDIN_API_VERSION",
        "YOUTUBE_CLIENT_ID",
        "YOUTUBE_CLIENT_SECRET",
        "YOUTUBE_REDIRECT_URI",
        "X_CLIENT_ID",
        "X_CLIENT_SECRET",
        "X_REDIRECT_URI",
        "PINTEREST_CLIENT_ID",
        "PINTEREST_CLIENT_SECRET",
        "PINTEREST_REDIRECT_URI",
        "WHATSAPP_APP_ID",
        "WHATSAPP_APP_SECRET",
        "WHATSAPP_PHONE_NUMBER_ID",
        "WHATSAPP_BUSINESS_ACCOUNT_ID",
        "WHATSAPP_ACCESS_TOKEN",
        "WHATSAPP_CONFIG_ID",
        "WHATSAPP_WEBHOOK_VERIFY_TOKEN",
        "WHATSAPP_REDIRECT_URI",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_BOT_USERNAME",
        "TELEGRAM_BOT_ID",
        "TELEGRAM_CHAT_ID",
        "TELEGRAM_API_BASE_URL",
        "TELEGRAM_WEBHOOK_SECRET",
        "R2_ACCOUNT_ID",
        "R2_ACCESS_KEY",
        "R2_SECRET_KEY",
        "R2_BUCKET",
        "R2_ENDPOINT_URL",
        "EMAIL_PROVIDER",
        "SMTP_HOST",
        "SMTP_USERNAME",
        "SMTP_PASSWORD",
        "EMAIL_FROM",
        "EMAIL_FROM_NAME",
        mode="before",
    )
    @classmethod
    def _strip_oauth_whitespace(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip()
        return value

    @model_validator(mode="after")
    def _validate_security_settings(self) -> "Settings":
        env = self.APP_ENV.lower()
        is_prod = env == "production"

        if is_prod:
            if (
                self.JWT_SECRET.strip().lower() in _INSECURE_PLACEHOLDERS
                or len(self.JWT_SECRET) < 32
            ):
                raise ValueError(
                    "Production mode requires a strong JWT_SECRET (at least 32 characters)."
                )
            if not self.TOKEN_ENCRYPTION_KEY:
                raise ValueError("Production mode requires TOKEN_ENCRYPTION_KEY (Fernet key).")
            try:
                Fernet(self.TOKEN_ENCRYPTION_KEY.encode("utf-8"))
            except Exception as exc:
                raise ValueError("Invalid TOKEN_ENCRYPTION_KEY format in production.") from exc

            if "*" in self.ALLOWED_ORIGINS:
                raise ValueError("Wildcard '*' in ALLOWED_ORIGINS is forbidden in production.")
            if not self.COOKIE_SECURE:
                raise ValueError("COOKIE_SECURE must be true in production.")
            if self.DEBUG:
                raise ValueError("DEBUG must be false in production.")
        else:
            if not self.JWT_SECRET:
                self.JWT_SECRET = secrets.token_urlsafe(48)
            if not self.TOKEN_ENCRYPTION_KEY:
                self.TOKEN_ENCRYPTION_KEY = Fernet.generate_key().decode("utf-8")
            else:
                # Validate explicitly provided key even in dev
                Fernet(self.TOKEN_ENCRYPTION_KEY.encode("utf-8"))

            if "*" in self.ALLOWED_ORIGINS:
                raise ValueError("Wildcard '*' in ALLOWED_ORIGINS is disallowed with credentials.")

        if not self.R2_ENDPOINT_URL and self.R2_ACCOUNT_ID:
            self.R2_ENDPOINT_URL = f"https://{self.R2_ACCOUNT_ID}.r2.cloudflarestorage.com"

        return self

    @property
    def is_production(self) -> bool:
        return self.APP_ENV.lower() == "production"

    @property
    def is_test(self) -> bool:
        return self.APP_ENV.lower() == "test"

    @property
    def is_development(self) -> bool:
        return self.APP_ENV.lower() in ("development", "dev", "local")

    @property
    def active_database_name(self) -> str:
        if self.is_test:
            return self.MONGODB_TEST_DATABASE
        return self.MONGODB_DATABASE

    @property
    def docs_enabled(self) -> bool:
        if self.is_production:
            return False
        return self.ENABLE_API_DOCS

    @property
    def r2_configured(self) -> bool:
        return bool(
            self.R2_ACCOUNT_ID and self.R2_ACCESS_KEY and self.R2_SECRET_KEY and self.R2_BUCKET
        )

    @property
    def email_configured(self) -> bool:
        provider = self.EMAIL_PROVIDER.lower().strip()
        if is_placeholder_value(self.EMAIL_FROM):
            return False
        if provider == "smtp":
            return bool(
                not is_placeholder_value(self.SMTP_HOST)
                and self.SMTP_PORT > 0
                and not is_placeholder_value(self.SMTP_USERNAME)
                and not is_placeholder_value(self.SMTP_PASSWORD)
            )
        return False

    def validate_frontend_url(self) -> tuple[bool, str | None]:
        """Validate FRONTEND_URL so production verification emails never link to localhost."""
        raw = self.FRONTEND_URL.strip()
        if not raw or any(ch.isspace() for ch in raw):
            return False, "FRONTEND_URL is missing or contains whitespace."
        parsed = urlparse(raw)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False, "FRONTEND_URL must be a valid http or https URL."
        if self.is_production:
            if parsed.scheme != "https":
                return False, "FRONTEND_URL must use https in production."
            if parsed.hostname.lower() in {"localhost", "127.0.0.1", "0.0.0.0"}:  # noqa: S104
                return False, "FRONTEND_URL cannot point to localhost in production."
        return True, None

    @property
    def active_ai_model(self) -> str:
        provider = self.AI_PROVIDER.lower().strip()
        if provider == "gemini":
            return (self.GEMINI_MODEL or self.AI_MODEL or "gemini-4-hydrogen").strip()
        return (self.AI_MODEL or "gpt-4o-mini").strip()

    @property
    def ai_configured(self) -> bool:
        if not self.AI_GENERATION_ENABLED or not self.FEATURE_FLAGS.get("ai_generation", True):
            return False
        provider = self.AI_PROVIDER.lower().strip()
        if provider == "gemini":
            return bool(self.GEMINI_API_KEY and not is_placeholder_value(self.GEMINI_API_KEY))
        if provider == "openai":
            return bool(self.OPENAI_API_KEY and not is_placeholder_value(self.OPENAI_API_KEY))
        return False

    def validate_google_oauth_config(self) -> tuple[bool, str | None]:
        """Validate Google website login OAuth settings without exposing secrets."""
        if is_placeholder_value(self.GOOGLE_CLIENT_ID) or is_placeholder_value(
            self.GOOGLE_CLIENT_SECRET
        ):
            return (
                False,
                "Google OAuth credentials (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET) are missing or contain placeholder values.",
            )
        try:
            validate_redirect_uri(
                self.GOOGLE_REDIRECT_URI,
                field_name="GOOGLE_REDIRECT_URI",
                is_production=self.is_production,
            )
        except ValueError as exc:
            return False, str(exc)
        return True, None

    @property
    def whatsapp_oauth_configured(self) -> bool:
        return bool(
            not is_placeholder_value(self.WHATSAPP_APP_ID)
            and not is_placeholder_value(self.WHATSAPP_APP_SECRET)
        )

    @property
    def whatsapp_cloud_api_configured(self) -> bool:
        return bool(
            not is_placeholder_value(self.WHATSAPP_PHONE_NUMBER_ID)
            and not is_placeholder_value(self.WHATSAPP_BUSINESS_ACCOUNT_ID)
            and not is_placeholder_value(self.WHATSAPP_ACCESS_TOKEN)
        )

    def validate_platform_config(self, platform: str) -> tuple[bool, str | None]:
        """Validate configuration status for any individual platform without crashing startup."""
        plat = platform.lower().strip()
        if plat == "google":
            return self.validate_google_oauth_config()
        if plat == "facebook":
            if is_placeholder_value(self.FACEBOOK_APP_ID) or is_placeholder_value(
                self.FACEBOOK_APP_SECRET
            ):
                return False, "Missing FACEBOOK_CLIENT_ID / FACEBOOK_CLIENT_SECRET."
            try:
                validate_redirect_uri(
                    self.FACEBOOK_REDIRECT_URI,
                    field_name="FACEBOOK_REDIRECT_URI",
                    is_production=self.is_production,
                )
            except ValueError as exc:
                return False, str(exc)
            return True, None
        if plat == "instagram":
            if is_placeholder_value(self.INSTAGRAM_APP_ID) or is_placeholder_value(
                self.INSTAGRAM_APP_SECRET
            ):
                return False, "Missing INSTAGRAM_CLIENT_ID / INSTAGRAM_CLIENT_SECRET."
            if is_placeholder_value(self.INSTAGRAM_CONFIG_ID):
                return (
                    False,
                    "Missing INSTAGRAM_CONFIG_ID for Meta Instagram API with Unified Login.",
                )
            try:
                validate_redirect_uri(
                    self.INSTAGRAM_REDIRECT_URI,
                    field_name="INSTAGRAM_REDIRECT_URI",
                    is_production=self.is_production,
                )
            except ValueError as exc:
                return False, str(exc)
            return True, None
        if plat == "youtube":
            if is_placeholder_value(self.YOUTUBE_CLIENT_ID) or is_placeholder_value(
                self.YOUTUBE_CLIENT_SECRET
            ):
                return False, "Missing YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET."
            try:
                validate_redirect_uri(
                    self.YOUTUBE_REDIRECT_URI,
                    field_name="YOUTUBE_REDIRECT_URI",
                    is_production=self.is_production,
                )
            except ValueError as exc:
                return False, str(exc)
            return True, None
        if plat == "x":
            if is_placeholder_value(self.X_CLIENT_ID) or is_placeholder_value(self.X_CLIENT_SECRET):
                return False, "Missing X_CLIENT_ID / X_CLIENT_SECRET."
            try:
                validate_redirect_uri(
                    self.X_REDIRECT_URI,
                    field_name="X_REDIRECT_URI",
                    is_production=self.is_production,
                )
            except ValueError as exc:
                return False, str(exc)
            return True, None
        if plat == "pinterest":
            if is_placeholder_value(self.PINTEREST_CLIENT_ID) or is_placeholder_value(
                self.PINTEREST_CLIENT_SECRET
            ):
                return False, "Missing PINTEREST_CLIENT_SECRET (configuration incomplete)."
            if not self.PINTEREST_ENABLED:
                return False, "Pinterest is disabled pending trial access approval (PINTEREST_ENABLED=false)."
            try:
                validate_redirect_uri(
                    self.PINTEREST_REDIRECT_URI,
                    field_name="PINTEREST_REDIRECT_URI",
                    is_production=self.is_production,
                )
            except ValueError as exc:
                return False, str(exc)
            return True, None
        if plat == "telegram":
            if is_placeholder_value(self.TELEGRAM_BOT_TOKEN):
                return False, "Missing TELEGRAM_BOT_TOKEN."
            if not self.TELEGRAM_API_BASE_URL.startswith("https://"):
                return False, "TELEGRAM_API_BASE_URL must use https://."
            return True, None
        if plat == "whatsapp":
            if not (self.whatsapp_cloud_api_configured or self.whatsapp_oauth_configured):
                return False, "Missing WhatsApp Cloud API or Embedded Signup credentials."
            if self.whatsapp_oauth_configured and self.WHATSAPP_REDIRECT_URI:
                try:
                    validate_redirect_uri(
                        self.WHATSAPP_REDIRECT_URI,
                        field_name="WHATSAPP_REDIRECT_URI",
                        is_production=self.is_production,
                    )
                except ValueError as exc:
                    return False, str(exc)
            return True, None
        if plat == "linkedin":
            if is_placeholder_value(self.LINKEDIN_CLIENT_ID) or is_placeholder_value(
                self.LINKEDIN_CLIENT_SECRET
            ):
                return False, "Missing LINKEDIN_CLIENT_ID / LINKEDIN_CLIENT_SECRET."
            try:
                validate_redirect_uri(
                    self.LINKEDIN_REDIRECT_URI,
                    field_name="LINKEDIN_REDIRECT_URI",
                    is_production=self.is_production,
                )
            except ValueError as exc:
                return False, str(exc)
            return True, None
        return False, f"Unknown platform '{platform}'."

    @property
    def integration_status(self) -> dict[str, bool]:
        return {
            "google": self.validate_platform_config("google")[0],
            "facebook": self.validate_platform_config("facebook")[0],
            "instagram": self.validate_platform_config("instagram")[0],
            "linkedin": self.validate_platform_config("linkedin")[0],
            "x": self.validate_platform_config("x")[0],
            "youtube": self.validate_platform_config("youtube")[0],
            "pinterest": self.validate_platform_config("pinterest")[0],
            "whatsapp": self.validate_platform_config("whatsapp")[0],
            "telegram": self.validate_platform_config("telegram")[0],
            "r2_storage": self.r2_configured,
            "email": self.email_configured,
            "ai": self.ai_configured,
        }

    def resolve_frontend_origin(self, request: Any | None = None) -> str:
        """Resolve an allowlisted frontend origin from the request, falling back to FRONTEND_URL."""
        fallback = self.FRONTEND_URL.strip().rstrip("/") or "http://localhost:3000"
        if request is None:
            return fallback

        allowed_map = {
            norm: norm
            for origin in self.ALLOWED_ORIGINS
            if (norm := extract_origin(origin)) is not None
        }
        headers = getattr(request, "headers", None)
        if headers is not None:
            backend_only_hosts = {"api.knora.in", "localhost:8000", "127.0.0.1:8000"}
            for header_name in ("origin", "referer"):
                candidate = extract_origin(headers.get(header_name))
                if candidate and candidate in allowed_map:
                    parsed_c = urlparse(candidate)
                    if (parsed_c.netloc or "").lower() not in backend_only_hosts:
                        return candidate
        return fallback

    def resolve_cookie_domain(self, request: Any | None = None) -> str | None:
        """Resolve cookie domain cleanly without breaking localhost cookies."""
        if self.COOKIE_DOMAIN:
            return self.COOKIE_DOMAIN
        if request is None:
            return None
        _, _, hostname = extract_request_host_info(request)
        if hostname and (hostname == "knora.in" or hostname.endswith(".knora.in")):
            return ".knora.in"
        return None

    def resolve_oauth_redirect_uri(
        self,
        *,
        default_uri: str,
        callback_path: str,
        request: Any | None = None,
    ) -> str:
        """Resolve OAuth callback URL cleanly across localhost dev and https://api.knora.in."""
        if self.is_test or request is None:
            return default_uri

        _, netloc, hostname = extract_request_host_info(request)
        if not hostname:
            return default_uri

        allowed_hosts = {h.lower() for h in self.ALLOWED_HOSTS if h}
        if "*" not in allowed_hosts and hostname not in allowed_hosts:
            return default_uri

        clean_path = callback_path if callback_path.startswith("/") else f"/{callback_path}"
        if hostname in ("localhost", "127.0.0.1"):
            parsed_def = urlparse(default_uri) if default_uri else None
            def_host = (parsed_def.hostname or "").lower() if parsed_def else ""
            known_local_or_prod = {"", "localhost", "127.0.0.1", "api.knora.in", "knora.in", "www.knora.in"}
            if def_host not in known_local_or_prod:
                return default_uri
            port = netloc.split(":", 1)[1] if netloc and ":" in netloc else "8000"
            return f"http://localhost:{port}{clean_path}"

        if hostname in ("api.knora.in", "knora.in", "www.knora.in"):
            return f"https://api.knora.in{clean_path}"

        return default_uri


def extract_origin(raw: str | None) -> str | None:
    """Extract normalized scheme://netloc origin from a URL or Origin header."""
    if not raw or not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    parsed = urlparse(stripped)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def extract_request_host_info(request: Any | None) -> tuple[str | None, str | None, str | None]:
    """Return (scheme, netloc, lowercase_hostname) honoring X-Forwarded-* headers."""
    if request is None:
        return None, None, None
    headers = getattr(request, "headers", None)
    url = getattr(request, "url", None)

    raw_proto = (headers.get("x-forwarded-proto") if headers else None) or ""
    scheme = raw_proto.split(",")[0].strip().lower() if raw_proto.strip() else None
    if not scheme and url is not None and getattr(url, "scheme", None):
        scheme = str(url.scheme).lower()

    raw_fwd_host = (headers.get("x-forwarded-host") if headers else None) or ""
    raw_host_hdr = (headers.get("host") if headers else None) or ""
    netloc = (
        raw_fwd_host.split(",")[0].strip().lower()
        if raw_fwd_host.strip()
        else (
            raw_host_hdr.split(",")[0].strip().lower()
            if raw_host_hdr.strip()
            else (str(url.netloc).lower() if url is not None and getattr(url, "netloc", None) else None)
        )
    )
    hostname = netloc.split(":", 1)[0].lower() if netloc else None
    return scheme, netloc, hostname


def is_https_request(request: Any | None) -> bool:
    """Return True if the request arrived over HTTPS directly or via reverse proxy."""
    scheme, _, _ = extract_request_host_info(request)
    return scheme == "https"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
