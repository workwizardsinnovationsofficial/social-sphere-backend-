from enum import StrEnum


class SocialPlatform(StrEnum):
    FACEBOOK = "facebook"
    INSTAGRAM = "instagram"
    LINKEDIN = "linkedin"
    X = "x"
    YOUTUBE = "youtube"
    PINTEREST = "pinterest"
    WHATSAPP = "whatsapp"
    TELEGRAM = "telegram"


class AccountType(StrEnum):
    FACEBOOK_PAGE = "facebook_page"
    INSTAGRAM_BUSINESS = "instagram_business"
    INSTAGRAM_CREATOR = "instagram_creator"
    LINKEDIN_PERSON = "linkedin_person"
    LINKEDIN_ORGANIZATION = "linkedin_organization"
    X_USER = "x_user"
    YOUTUBE_CHANNEL = "youtube_channel"
    PINTEREST_ACCOUNT = "pinterest_account"
    WHATSAPP_BUSINESS = "whatsapp_business"
    TELEGRAM_CHANNEL = "telegram_channel"
    TELEGRAM_GROUP = "telegram_group"
    TELEGRAM_PRIVATE = "telegram_private"


class ConnectionStatus(StrEnum):
    CONNECTED = "connected"
    EXPIRED = "expired"
    REVOKED = "revoked"
    ERROR = "error"
    DISCONNECTED = "disconnected"
