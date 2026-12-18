from dataclasses import dataclass, field

from app.enums.social import AccountType, SocialPlatform


class ErrorCode:
    UNAUTHORIZED = "UNAUTHORIZED"
    FORBIDDEN = "FORBIDDEN"
    EMAIL_NOT_VERIFIED = "EMAIL_NOT_VERIFIED"
    INVALID_CREDENTIALS = "INVALID_CREDENTIALS"
    OTP_INVALID = "OTP_INVALID"
    OTP_EXPIRED = "OTP_EXPIRED"
    OTP_ATTEMPTS_EXCEEDED = "OTP_ATTEMPTS_EXCEEDED"
    TWO_FACTOR_REQUIRED = "TWO_FACTOR_REQUIRED"
    TOKEN_EXPIRED = "TOKEN_EXPIRED"  # noqa: S105
    TOKEN_INVALID = "TOKEN_INVALID"  # noqa: S105
    TOKEN_REUSE_DETECTED = "TOKEN_REUSE_DETECTED"  # noqa: S105
    CSRF_ERROR = "CSRF_ERROR"
    RESOURCE_NOT_FOUND = "RESOURCE_NOT_FOUND"
    CONFLICT = "CONFLICT"
    VERSION_CONFLICT = "VERSION_CONFLICT"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    RATE_LIMITED = "RATE_LIMITED"
    UNSUPPORTED_OPERATION = "UNSUPPORTED_OPERATION"
    PROVIDER_ERROR = "PROVIDER_ERROR"
    PROVIDER_UNCONFIGURED = "PROVIDER_UNCONFIGURED"
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
    MEDIA_NOT_READY = "MEDIA_NOT_READY"
    MEDIA_IN_USE = "MEDIA_IN_USE"
    CONFIRMATION_REQUIRED = "CONFIRMATION_REQUIRED"
    OAUTH_STATE_INVALID = "OAUTH_STATE_INVALID"
    WEBHOOK_SIGNATURE_INVALID = "WEBHOOK_SIGNATURE_INVALID"
    INTERNAL_ERROR = "INTERNAL_ERROR"


@dataclass(frozen=True, slots=True)
class PlatformCapabilities:
    platform: SocialPlatform
    display_name: str
    max_text_length: int
    max_title_length: int | None
    max_hashtags: int
    max_tags_chars: int | None
    supports_text_only: bool
    supports_image: bool
    supports_video: bool
    max_images: int
    max_videos: int
    supported_account_types: tuple[AccountType, ...]
    supports_analytics: bool
    supports_status_check: bool
    rate_limit_per_minute: int
    supports_delete: bool = False
    unsupported_notes: tuple[str, ...] = field(default_factory=tuple)


PLATFORM_CAPABILITIES: dict[SocialPlatform, PlatformCapabilities] = {
    SocialPlatform.INSTAGRAM: PlatformCapabilities(
        platform=SocialPlatform.INSTAGRAM,
        display_name="Instagram",
        max_text_length=2200,
        max_title_length=None,
        max_hashtags=30,
        max_tags_chars=None,
        supports_text_only=False,
        supports_image=True,
        supports_video=True,
        max_images=10,
        max_videos=10,
        supported_account_types=(AccountType.INSTAGRAM_BUSINESS, AccountType.INSTAGRAM_CREATOR),
        supports_analytics=True,
        supports_status_check=True,
        rate_limit_per_minute=20,
        supports_delete=True,
        unsupported_notes=(
            "Requires an Instagram Business or Creator account assigned via Meta Unified Login (`instagram_content_publish`); personal accounts cannot publish via API.",
            "Feed Posts support single JPEG images (up to 8 MB) or 2-10 item carousels; standalone Feed videos are deprecated in Graph API v22.0 (publish as Reel or Story).",
            "Reels require an MP4/MOV video (3s-900s). Stories support a single image or video without API captions, hashtags, or interactive stickers.",
            "First comments require `instagram_manage_comments` (Post & Reel only); API location tagging requires a numeric Facebook Place `location_id`.",
        ),
    ),
    SocialPlatform.FACEBOOK: PlatformCapabilities(
        platform=SocialPlatform.FACEBOOK,
        display_name="Facebook Pages",
        max_text_length=63206,
        max_title_length=None,
        max_hashtags=30,
        max_tags_chars=None,
        supports_text_only=True,
        supports_image=True,
        supports_video=True,
        max_images=10,
        max_videos=1,
        supported_account_types=(AccountType.FACEBOOK_PAGE,),
        supports_analytics=True,
        supports_status_check=True,
        rate_limit_per_minute=30,
        supports_delete=True,
        unsupported_notes=(
            "Only Facebook Pages are supported for API publishing; personal Facebook profile publishing is unsupported.",
        ),
    ),
    SocialPlatform.LINKEDIN: PlatformCapabilities(
        platform=SocialPlatform.LINKEDIN,
        display_name="LinkedIn",
        max_text_length=3000,
        max_title_length=None,
        max_hashtags=15,
        max_tags_chars=None,
        supports_text_only=True,
        supports_image=True,
        supports_video=True,
        max_images=9,
        max_videos=1,
        supported_account_types=(AccountType.LINKEDIN_PERSON, AccountType.LINKEDIN_ORGANIZATION),
        supports_analytics=True,
        supports_status_check=True,
        rate_limit_per_minute=25,
        supports_delete=True,
        unsupported_notes=(),
    ),
    SocialPlatform.X: PlatformCapabilities(
        platform=SocialPlatform.X,
        display_name="X (Twitter)",
        max_text_length=280,
        max_title_length=None,
        max_hashtags=10,
        max_tags_chars=None,
        supports_text_only=True,
        supports_image=True,
        supports_video=True,
        max_images=4,
        max_videos=1,
        supported_account_types=(AccountType.X_USER,),
        supports_analytics=True,
        supports_status_check=True,
        rate_limit_per_minute=15,
        supports_delete=True,
        unsupported_notes=(
            "X API v2 write access and engagement metrics depend on developer tier (Free/Basic/Pro).",
        ),
    ),
    SocialPlatform.YOUTUBE: PlatformCapabilities(
        platform=SocialPlatform.YOUTUBE,
        display_name="YouTube",
        max_text_length=5000,
        max_title_length=100,
        max_hashtags=15,
        max_tags_chars=500,
        supports_text_only=False,
        supports_image=False,
        supports_video=True,
        max_images=0,
        max_videos=1,
        supported_account_types=(AccountType.YOUTUBE_CHANNEL,),
        supports_analytics=True,
        supports_status_check=True,
        rate_limit_per_minute=10,
        supports_delete=True,
        unsupported_notes=(
            "YouTube Data API v3 supports video uploads only; ordinary text/image Community posts have no official publishing API.",
        ),
    ),
    SocialPlatform.PINTEREST: PlatformCapabilities(
        platform=SocialPlatform.PINTEREST,
        display_name="Pinterest",
        max_text_length=500,
        max_title_length=100,
        max_hashtags=20,
        max_tags_chars=None,
        supports_text_only=False,
        supports_image=True,
        supports_video=True,
        max_images=5,
        max_videos=1,
        supported_account_types=(AccountType.PINTEREST_ACCOUNT,),
        supports_analytics=True,
        supports_status_check=True,
        rate_limit_per_minute=20,
        supports_delete=True,
        unsupported_notes=(
            "Pinterest integration is currently disabled pending trial access approval and client secret configuration.",
            "Pinterest Pins require a target board_id and an image or video media source.",
        ),
    ),
    SocialPlatform.WHATSAPP: PlatformCapabilities(
        platform=SocialPlatform.WHATSAPP,
        display_name="WhatsApp Business",
        max_text_length=4096,
        max_title_length=None,
        max_hashtags=5,
        max_tags_chars=None,
        supports_text_only=True,
        supports_image=True,
        supports_video=True,
        max_images=1,
        max_videos=1,
        supported_account_types=(AccountType.WHATSAPP_BUSINESS,),
        supports_analytics=False,
        supports_status_check=False,
        rate_limit_per_minute=30,
        supports_delete=False,
        unsupported_notes=(
            "WhatsApp personal Status updates and Channels are not supported via standard Cloud API.",
            "WhatsApp Business Cloud API messages require an opted-in recipient phone number and an approved template outside the 24-hour customer service window.",
            "Delivered/Read statuses are updated asynchronously by Meta webhooks; standard Cloud API does not support recalling delivered messages.",
        ),
    ),
    SocialPlatform.TELEGRAM: PlatformCapabilities(
        platform=SocialPlatform.TELEGRAM,
        display_name="Telegram",
        max_text_length=4096,
        max_title_length=None,
        max_hashtags=20,
        max_tags_chars=None,
        supports_text_only=True,
        supports_image=True,
        supports_video=True,
        max_images=10,
        max_videos=10,
        supported_account_types=(
            AccountType.TELEGRAM_CHANNEL,
            AccountType.TELEGRAM_GROUP,
            AccountType.TELEGRAM_PRIVATE,
        ),
        supports_analytics=False,
        supports_status_check=False,
        rate_limit_per_minute=20,
        supports_delete=True,
        unsupported_notes=(
            "Bot must be added as an administrator (with post permission for channels) and destination ownership must be verified.",
            "Telegram Bot API does not expose historical post views, reach, impressions, or audience demographics.",
        ),
    ),
}


ALLOWED_IMAGE_MIME_TYPES: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}

ALLOWED_VIDEO_MIME_TYPES: dict[str, str] = {
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
}

ALLOWED_DOCUMENT_MIME_TYPES: dict[str, str] = {
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "text/plain": ".txt",
}

ALLOWED_AUDIO_MIME_TYPES: dict[str, str] = {
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/ogg": ".ogg",
    "audio/aac": ".aac",
    "audio/wav": ".wav",
    "audio/amr": ".amr",
}

IG_IMAGE_MAX_BYTES = 8 * 1024 * 1024
IG_CAPTION_MAX_CHARS = 2200
IG_MIN_ASPECT_RATIO = 0.8
IG_MAX_ASPECT_RATIO = 1.91
IG_REEL_MIN_DURATION_SECONDS = 3.0
IG_REEL_MAX_DURATION_SECONDS = 900.0
IG_STORY_MAX_DURATION_SECONDS = 60.0
IG_ALLOWED_IMAGE_MIMES: frozenset[str] = frozenset({"image/jpeg"})
IG_ALLOWED_VIDEO_MIMES: frozenset[str] = frozenset({"video/mp4", "video/quicktime"})

SENSITIVE_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "password",
        "current_password",
        "new_password",
        "confirm_password",
        "password_hash",
        "otp",
        "otp_code",
        "otp_digest",
        "otp_secret",
        "reset_token",
        "reauth_token",
        "access_token",
        "refresh_token",
        "access_token_encrypted",
        "refresh_token_encrypted",
        "token",
        "token_hash",
        "secret",
        "client_secret",
        "app_secret",
        "api_key",
        "authorization",
        "cookie",
        "set-cookie",
        "x-csrf-token",
        "csrf_token",
        "jwt_secret",
        "token_encryption_key",
        "r2_secret_key",
        "smtp_password",
        "resend_api_key",
        "brevo_api_key",
        "openai_api_key",
        "code_verifier",
        "telegram_bot_token",
        "telegram_webhook_secret",
        "whatsapp_access_token",
        "whatsapp_webhook_verify_token",
    }
)
