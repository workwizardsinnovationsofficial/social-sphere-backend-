from app.core.config import Settings, get_settings
from app.core.exceptions import ValidationException
from app.enums.social import SocialPlatform
from app.integrations.base import BaseSocialAdapter
from app.integrations.facebook.adapter import FacebookAdapter
from app.integrations.instagram.adapter import InstagramAdapter
from app.integrations.linkedin.adapter import LinkedInAdapter
from app.integrations.pinterest.adapter import PinterestAdapter
from app.integrations.telegram.adapter import TelegramAdapter
from app.integrations.twitter.adapter import XAdapter
from app.integrations.whatsapp.adapter import WhatsAppAdapter
from app.integrations.youtube.adapter import YouTubeAdapter

_ADAPTER_MAP: dict[SocialPlatform, type[BaseSocialAdapter]] = {
    SocialPlatform.FACEBOOK: FacebookAdapter,
    SocialPlatform.INSTAGRAM: InstagramAdapter,
    SocialPlatform.LINKEDIN: LinkedInAdapter,
    SocialPlatform.X: XAdapter,
    SocialPlatform.YOUTUBE: YouTubeAdapter,
    SocialPlatform.PINTEREST: PinterestAdapter,
    SocialPlatform.WHATSAPP: WhatsAppAdapter,
    SocialPlatform.TELEGRAM: TelegramAdapter,
}


def get_social_adapter(
    platform: SocialPlatform | str,
    *,
    settings: Settings | None = None,
) -> BaseSocialAdapter:
    try:
        plat = SocialPlatform(platform)
    except ValueError as exc:
        raise ValidationException(message=f"Unsupported social platform: {platform}") from exc
    cls = _ADAPTER_MAP[plat]
    return cls(settings=settings or get_settings())


def list_all_adapters(*, settings: Settings | None = None) -> list[BaseSocialAdapter]:
    cfg = settings or get_settings()
    return [cls(settings=cfg) for cls in _ADAPTER_MAP.values()]
