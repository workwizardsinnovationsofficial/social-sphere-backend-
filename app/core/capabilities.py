import re
from typing import Any

from app.core.config import Settings, get_settings
from app.core.constants import (
    IG_CAPTION_MAX_CHARS,
    IG_IMAGE_MAX_BYTES,
    IG_REEL_MAX_DURATION_SECONDS,
    IG_REEL_MIN_DURATION_SECONDS,
    IG_STORY_MAX_DURATION_SECONDS,
    PLATFORM_CAPABILITIES,
)
from app.enums.social import AccountType, ConnectionStatus, SocialPlatform


def parse_oauth_scopes(raw: Any) -> list[str]:
    """Normalize OAuth scopes from space- or comma-separated strings/lists into clean unique tokens."""
    if not raw:
        return []
    items = raw if isinstance(raw, (list, tuple, set)) else [raw]
    out: list[str] = []
    seen: set[str] = set()
    for entry in items:
        if not entry:
            continue
        for token in re.split(r"[\s,]+", str(entry).strip()):
            cleaned = token.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
    return out


def resolve_linkedin_author_urn(account: dict[str, Any]) -> tuple[str | None, bool]:
    """Return canonical (author_urn, is_organization) or (None, is_org) when missing/email-based."""
    pid = str(account.get("platform_account_id") or "").strip()
    acct_type = str(account.get("account_type") or "")
    if pid.startswith("urn:li:person:"):
        return pid, False
    if pid.startswith("urn:li:organization:"):
        return pid, True
    is_org = acct_type == AccountType.LINKEDIN_ORGANIZATION.value
    if not pid or "@" in pid:
        return None, is_org
    prefix = "urn:li:organization:" if is_org else "urn:li:person:"
    return f"{prefix}{pid}", is_org


def _base_media_constraints(platform: SocialPlatform) -> dict[str, Any]:
    if platform == SocialPlatform.INSTAGRAM:
        return {
            "allowed_image_mimes": ["image/jpeg", "image/png", "image/webp"],
            "allowed_video_mimes": ["video/mp4", "video/quicktime"],
            "max_image_bytes": IG_IMAGE_MAX_BYTES,
            "max_video_bytes": 500 * 1024 * 1024,
            "aspect_ratios": {
                "post": ["original", "1:1", "4:5", "1.91:1"],
                "carousel": ["original", "1:1", "4:5", "1.91:1"],
                "reel": ["9:16", "original", "4:5", "1:1"],
                "story": ["9:16", "original", "4:5", "1:1"],
            },
            "duration_limits": {
                "carousel_min": 3.0,
                "carousel_max": 60.0,
                "reel_min": IG_REEL_MIN_DURATION_SECONDS,
                "reel_max": IG_REEL_MAX_DURATION_SECONDS,
                "story_max": IG_STORY_MAX_DURATION_SECONDS,
            },
        }
    if platform == SocialPlatform.FACEBOOK:
        return {
            "allowed_image_mimes": ["image/jpeg", "image/png", "image/webp", "image/gif"],
            "allowed_video_mimes": ["video/mp4", "video/quicktime", "video/webm"],
            "max_image_bytes": 10 * 1024 * 1024,
            "max_video_bytes": 500 * 1024 * 1024,
            "aspect_ratios": {
                "text": ["original"],
                "photo": ["original", "1:1", "4:5", "16:9", "9:16"],
                "video": ["original", "16:9", "1:1", "4:5", "9:16"],
                "reel": ["9:16", "original", "4:5", "1:1"],
                "story": ["9:16", "original", "4:5", "1:1"],
            },
            "duration_limits": {
                "reel_min": 3.0,
                "reel_max": 90.0,
                "story_max": 60.0,
            },
        }
    if platform == SocialPlatform.YOUTUBE:
        return {
            "allowed_image_mimes": [],
            "allowed_video_mimes": ["video/mp4", "video/quicktime", "video/webm"],
            "max_image_bytes": 0,
            "max_video_bytes": 500 * 1024 * 1024,
            "thumbnail_mimes": ["image/jpeg", "image/png"],
            "thumbnail_max_bytes": 2 * 1024 * 1024,
            "aspect_ratios": {
                "video": ["16:9", "original", "1:1"],
                "shorts": ["9:16", "1:1"],
            },
            "duration_limits": {
                "shorts_max": 180.0,
            },
        }
    if platform == SocialPlatform.LINKEDIN:
        return {
            "allowed_image_mimes": ["image/jpeg", "image/png", "image/gif"],
            "allowed_video_mimes": ["video/mp4", "video/quicktime"],
            "allowed_document_mimes": [
                "application/pdf",
                "application/msword",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "application/vnd.ms-powerpoint",
                "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            ],
            "max_image_bytes": 10 * 1024 * 1024,
            "max_video_bytes": 500 * 1024 * 1024,
            "max_document_bytes": 100 * 1024 * 1024,
            "aspect_ratios": {
                "text": ["original"],
                "image": ["original", "1:1", "4:5", "16:9"],
                "carousel": ["original", "1:1", "4:5", "16:9"],
                "video": ["original", "16:9", "1:1", "4:5", "9:16"],
                "document": ["original"],
            },
            "duration_limits": {"video_min": 3.0, "video_max": 600.0},
        }
    if platform == SocialPlatform.WHATSAPP:
        return {
            "allowed_image_mimes": ["image/jpeg", "image/png", "image/webp"],
            "allowed_video_mimes": ["video/mp4", "video/3gpp"],
            "allowed_document_mimes": [
                "application/pdf",
                "application/msword",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "application/vnd.ms-powerpoint",
                "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                "text/plain",
            ],
            "allowed_audio_mimes": ["audio/aac", "audio/mp4", "audio/mpeg", "audio/amr", "audio/ogg"],
            "max_image_bytes": 5 * 1024 * 1024,
            "max_video_bytes": 16 * 1024 * 1024,
            "max_document_bytes": 100 * 1024 * 1024,
            "max_audio_bytes": 16 * 1024 * 1024,
            "aspect_ratios": {
                "image": ["original", "1:1", "4:5", "16:9", "9:16"],
                "video": ["original", "16:9", "1:1", "9:16"],
            },
            "duration_limits": {},
        }
    if platform == SocialPlatform.TELEGRAM:
        return {
            "allowed_image_mimes": ["image/jpeg", "image/png", "image/webp", "image/gif"],
            "allowed_video_mimes": ["video/mp4", "video/quicktime"],
            "allowed_document_mimes": [
                "application/pdf",
                "application/msword",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "application/vnd.ms-powerpoint",
                "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                "text/plain",
            ],
            "allowed_audio_mimes": ["audio/mpeg", "audio/mp4", "audio/ogg", "audio/aac", "audio/wav"],
            "max_image_bytes": 10 * 1024 * 1024,
            "max_video_bytes": 50 * 1024 * 1024,
            "max_document_bytes": 50 * 1024 * 1024,
            "max_audio_bytes": 50 * 1024 * 1024,
            "aspect_ratios": {
                "image": ["original", "1:1", "4:5", "16:9"],
                "album": ["original", "1:1", "4:5", "16:9"],
                "video": ["original", "16:9", "1:1", "9:16"],
            },
            "duration_limits": {},
        }
    if platform == SocialPlatform.X:
        return {
            "allowed_image_mimes": ["image/jpeg", "image/png", "image/webp", "image/gif"],
            "allowed_video_mimes": ["video/mp4", "video/quicktime"],
            "max_image_bytes": 5 * 1024 * 1024,
            "max_video_bytes": 512 * 1024 * 1024,
            "aspect_ratios": {
                "text": ["original"],
                "image": ["original", "1:1", "16:9", "9:16"],
                "video": ["original", "16:9", "1:1", "9:16"],
            },
            "duration_limits": {"video_max": 140.0},
        }
    if platform == SocialPlatform.PINTEREST:
        return {
            "allowed_image_mimes": ["image/jpeg", "image/png", "image/webp"],
            "allowed_video_mimes": ["video/mp4", "video/quicktime"],
            "max_image_bytes": 20 * 1024 * 1024,
            "max_video_bytes": 500 * 1024 * 1024,
            "aspect_ratios": {
                "image_pin": ["2:3", "original", "1:1", "9:16"],
                "video_pin": ["2:3", "9:16", "1:1", "16:9", "original"],
            },
            "duration_limits": {"video_min": 4.0, "video_max": 900.0},
        }
    return {
        "allowed_image_mimes": ["image/jpeg", "image/png", "image/webp"],
        "allowed_video_mimes": ["video/mp4"],
        "max_image_bytes": 16 * 1024 * 1024,
        "max_video_bytes": 16 * 1024 * 1024,
        "aspect_ratios": {},
        "duration_limits": {},
    }


def build_account_capabilities(
    account: dict[str, Any], settings: Settings | None = None
) -> dict[str, Any]:
    """Compute granular, authoritative capabilities for a connected social account."""
    cfg = settings or get_settings()
    platform = SocialPlatform(account["platform"])
    caps = PLATFORM_CAPABILITIES[platform]
    status = str(account.get("status") or ConnectionStatus.CONNECTED.value).lower()
    account_type = str(account.get("account_type") or "")
    platform_account_id = str(account.get("platform_account_id") or "").strip()
    parsed_scopes = parse_oauth_scopes(account.get("scopes"))
    scopes = {s.lower() for s in parsed_scopes}
    metadata = dict(account.get("metadata") or {})

    if platform == SocialPlatform.LINKEDIN:
        if platform_account_id.startswith("urn:li:person:"):
            account_type = AccountType.LINKEDIN_PERSON.value
        elif platform_account_id.startswith("urn:li:organization:"):
            account_type = AccountType.LINKEDIN_ORGANIZATION.value

    is_connected = status == ConnectionStatus.CONNECTED.value
    eligible_type = account_type in [t.value for t in caps.supported_account_types]
    configured_ok, config_issue = cfg.validate_platform_config(platform.value)

    missing_permissions: list[str] = []
    notes: list[str] = list(caps.unsupported_notes)
    eligibility_status = "supported"
    reconnect_required = False
    can_publish = is_connected and eligible_type and configured_ok

    if not configured_ok:
        eligibility_status = "temporarily_unavailable"
        can_publish = False
        if config_issue:
            notes.insert(0, config_issue)
    elif not is_connected:
        eligibility_status = "permission_required" if status in ("expired", "revoked") else "temporarily_unavailable"
        reconnect_required = True
        can_publish = False
    elif not eligible_type:
        eligibility_status = "account_not_eligible"
        can_publish = False

    supported_content_types: list[str] = []
    supported_settings: dict[str, Any] = {}
    api_version = cfg.META_GRAPH_VERSION if platform in (SocialPlatform.INSTAGRAM, SocialPlatform.FACEBOOK) else None
    api_tier: str | None = metadata.get("api_tier")

    if platform == SocialPlatform.INSTAGRAM:
        has_publish = is_connected and (
            not scopes or bool(scopes.intersection({"instagram_content_publish", "instagram_business_content_publish"}))
        )
        has_comments = is_connected and (
            not scopes or bool(scopes.intersection({"instagram_manage_comments", "instagram_business_manage_comments"}))
        )
        has_insights = is_connected and (
            not scopes or bool(scopes.intersection({"instagram_manage_insights", "instagram_business_manage_insights"}))
        )
        if is_connected and scopes and not has_publish:
            missing_permissions.append("instagram_content_publish")
            eligibility_status = "permission_required"
            reconnect_required = True
            can_publish = False
        if is_connected and scopes and not has_comments:
            missing_permissions.append("instagram_manage_comments")
        if is_connected and scopes and not has_insights:
            missing_permissions.append("instagram_manage_insights")

        if can_publish:
            supported_content_types = ["post", "carousel", "reel"]
            if account_type == AccountType.INSTAGRAM_BUSINESS.value:
                supported_content_types.append("story")
        supported_settings = {
            "caption_max_length": IG_CAPTION_MAX_CHARS,
            "max_hashtags": 30,
            "supports_collaborators": can_publish,
            "max_collaborators": 3,
            "supports_location_id": can_publish,
            "supports_ai_label": can_publish,
            "supports_alt_text": can_publish,
            "supports_reel_cover": can_publish,
            "supports_share_to_feed": can_publish,
            "supports_first_comment": has_comments,
            "supports_disable_comments": has_comments,
            "supports_hide_like_counts": False,
            "supports_story_captions": False,
            "supports_insights": has_insights,
        }

    elif platform == SocialPlatform.FACEBOOK:
        has_manage_posts = is_connected and (
            not scopes or "pages_manage_posts" in scopes
        )
        has_engagement = is_connected and (
            not scopes or "pages_manage_engagement" in scopes
        )
        has_insights = is_connected and (
            not scopes or "read_insights" in scopes
        )
        if is_connected and scopes and not has_manage_posts:
            missing_permissions.append("pages_manage_posts")
            eligibility_status = "permission_required"
            reconnect_required = True
            can_publish = False
        if can_publish:
            supported_content_types = ["text", "photo", "video", "reel", "story"]
        supported_settings = {
            "caption_max_length": caps.max_text_length,
            "supports_link_attachment": can_publish,
            "supports_video_title": can_publish,
            "supports_video_thumbnail": can_publish,
            "supports_location_id": can_publish,
            "supports_first_comment": has_engagement,
            "supports_collaborators": False,
            "supports_insights": has_insights,
        }

    elif platform == SocialPlatform.YOUTUBE:
        has_upload = is_connected and (
            not scopes
            or bool(
                scopes.intersection(
                    {
                        "https://www.googleapis.com/auth/youtube.upload",
                        "https://www.googleapis.com/auth/youtube",
                        "https://www.googleapis.com/auth/youtube.force-ssl",
                    }
                )
            )
        )
        has_readonly = is_connected and (
            not scopes
            or bool(
                scopes.intersection(
                    {
                        "https://www.googleapis.com/auth/youtube.readonly",
                        "https://www.googleapis.com/auth/youtube",
                        "https://www.googleapis.com/auth/youtube.force-ssl",
                    }
                )
            )
        )
        if is_connected and scopes and not has_upload:
            missing_permissions.append("https://www.googleapis.com/auth/youtube.upload")
            eligibility_status = "permission_required"
            reconnect_required = True
            can_publish = False
        if can_publish:
            supported_content_types = ["video", "shorts"]
        api_version = "v3"
        supported_settings = {
            "title_max_length": 100,
            "description_max_length": 5000,
            "tags_max_chars": 500,
            "requires_explicit_made_for_kids": True,
            "supports_custom_thumbnail": can_publish,
            "supports_playlists": has_readonly and has_upload,
            "supports_categories": True,
            "supports_language": True,
            "supports_recording_date": True,
            "supports_community_posts": False,
            "supports_standalone_images": False,
            "supports_insights": has_readonly,
        }

    elif platform == SocialPlatform.LINKEDIN:
        resolved_urn, is_org = resolve_linkedin_author_urn(
            {
                "platform_account_id": platform_account_id,
                "account_type": account_type,
            }
        )
        valid_author_urn = bool(resolved_urn)
        if not valid_author_urn:
            eligibility_status = "account_not_eligible"
            reconnect_required = True
            can_publish = False
            notes.append(
                "LinkedIn author URN is invalid or missing (must be urn:li:person:{member_id} or urn:li:organization:{id}). Reconnect your LinkedIn account."
            )

        has_member_write = is_connected and (not scopes or "w_member_social" in scopes)
        has_org_write = is_connected and (
            not scopes or bool(scopes.intersection({"w_organization_social", "rw_organization_admin"}))
        )
        has_org_read = is_connected and (
            not scopes or bool(scopes.intersection({"r_organization_social", "rw_organization_admin"}))
        )
        allowed_org_roles = {
            "ADMINISTRATOR",
            "CONTENT_ADMINISTRATOR",
            "DIRECT_SPONSORED_CONTENT_POSTER",
        }
        org_role = str(metadata.get("org_role") or "").upper().strip()
        has_valid_org_role = not org_role or org_role in allowed_org_roles

        if is_connected:
            if is_org:
                notes.append(
                    "LinkedIn organization page publishing requires Community Management API approval and admin role on the organization."
                )
                if scopes and not has_org_write:
                    missing_permissions.append("w_organization_social")
                    eligibility_status = "permission_required"
                    reconnect_required = True
                    can_publish = False
                if not has_valid_org_role:
                    eligibility_status = "permission_required"
                    reconnect_required = True
                    can_publish = False
                if scopes and not has_org_read:
                    missing_permissions.append("r_organization_social")
            elif scopes and not has_member_write:
                missing_permissions.append("w_member_social")
                eligibility_status = "permission_required"
                reconnect_required = True
                can_publish = False
                notes.append(
                    "Personal LinkedIn profile publishing requires the w_member_social permission. Reconnect LinkedIn to grant it."
                )
        if can_publish:
            supported_content_types = ["text", "image", "carousel", "video", "document"]
        api_version = cfg.LINKEDIN_API_VERSION
        supported_settings = {
            "caption_max_length": caps.max_text_length,
            "max_images": 9,
            "supports_link_attachment": can_publish,
            "supports_alt_text": can_publish,
            "supports_visibility": not is_org,
            "visibility_options": ["PUBLIC"] if is_org else ["PUBLIC", "CONNECTIONS"],
            "supports_disable_reshare": can_publish,
            "supports_document_pdf": can_publish,
            "supports_insights": is_org and has_org_read,
            "supports_delete": can_publish,
        }

    elif platform == SocialPlatform.WHATSAPP:
        has_msg = is_connected and (
            not scopes or "whatsapp_business_messaging" in scopes
        )
        if is_connected and scopes and not has_msg:
            missing_permissions.append("whatsapp_business_messaging")
            eligibility_status = "permission_required"
            reconnect_required = True
            can_publish = False
        if can_publish:
            supported_content_types = ["message", "text", "image", "video", "document", "audio", "template"]
        api_version = cfg.META_GRAPH_VERSION
        supported_settings = {
            "text_max_length": 4096,
            "caption_max_length": 1024,
            "requires_recipient_phone": True,
            "requires_explicit_confirmation": True,
            "requires_consent": True,
            "supports_templates": can_publish,
            "supports_document": can_publish,
            "supports_audio": can_publish,
            "supports_insights": False,
            "supports_delete": False,
            "supports_status_webhook": True,
        }

    elif platform == SocialPlatform.TELEGRAM:
        bot_perms = set(str(p) for p in (metadata.get("permissions") or []))
        if account_type == AccountType.TELEGRAM_CHANNEL.value and is_connected and bot_perms:
            if "can_post_messages" not in bot_perms:
                missing_permissions.append("can_post_messages")
                eligibility_status = "permission_required"
                reconnect_required = True
                can_publish = False
        if can_publish:
            supported_content_types = ["text", "image", "album", "video", "document", "audio", "animation"]
        api_version = "BotAPI"
        supported_settings = {
            "text_max_length": 4096,
            "caption_max_length": 1024,
            "max_images": 10,
            "supports_parse_mode": True,
            "parse_mode_options": ["plain", "HTML", "MarkdownV2"],
            "supports_document": can_publish,
            "supports_audio": can_publish,
            "supports_animation": can_publish,
            "supports_insights": False,
            "supports_delete": can_publish,
        }

    elif platform == SocialPlatform.X:
        has_write = is_connected and (not scopes or "tweet.write" in scopes)
        has_media = is_connected and (not scopes or "media.write" in scopes or "tweet.write" in scopes)
        if is_connected and scopes and not has_write:
            missing_permissions.append("tweet.write")
            eligibility_status = "permission_required"
            reconnect_required = True
            can_publish = False
        if is_connected and scopes and "media.write" not in scopes:
            missing_permissions.append("media.write")
        max_len = int(metadata.get("max_text_length") or caps.max_text_length)
        if can_publish:
            supported_content_types = ["text", "image", "video"] if has_media else ["text"]
        api_version = "v2"
        supported_settings = {
            "caption_max_length": max_len,
            "max_images": 4,
            "supports_alt_text": has_media,
            "supports_reply_settings": can_publish,
            "reply_settings_options": ["everyone", "mentionedUsers", "following", "subscribers", "verified"],
            "long_form_enabled": max_len > 280,
            "supports_insights": is_connected,
        }

    elif platform == SocialPlatform.PINTEREST:
        has_pins_write = is_connected and (not scopes or "pins:write" in scopes)
        has_boards_read = is_connected and (not scopes or "boards:read" in scopes)
        if is_connected and scopes and not has_pins_write:
            missing_permissions.append("pins:write")
            eligibility_status = "permission_required"
            reconnect_required = True
            can_publish = False
        if can_publish:
            supported_content_types = ["image_pin", "video_pin"]
        api_version = "v5"
        supported_settings = {
            "title_max_length": 100,
            "description_max_length": 500,
            "requires_board": True,
            "supports_board_sections": has_boards_read,
            "supports_destination_link": can_publish,
            "supports_alt_text": can_publish,
            "supports_video_cover": can_publish,
            "supports_insights": is_connected and ("pins:read" in scopes or not scopes),
        }

    return {
        "platform": platform.value,
        "account_type": account_type,
        "eligibility_status": eligibility_status,
        "can_publish": can_publish,
        "reconnect_required": reconnect_required,
        "missing_permissions": missing_permissions,
        "supported_content_types": supported_content_types,
        "supported_settings": supported_settings,
        "media_constraints": _base_media_constraints(platform),
        "api_tier": api_tier,
        "api_version": api_version,
        "notes": notes,
    }


def resolve_platform_content_type(
    shared_content_type: str | None,
    platform: str | SocialPlatform,
    media_items: list[dict[str, Any]] | None = None,
) -> tuple[str | None, bool, str | None]:
    """Central platform capability mapping for synchronized main content types.

    Returns (platform_content_type, is_supported, incompatibility_message).
    Never silently downgrades Stories or image Posts into unsupported formats.
    """
    plat = platform.value if isinstance(platform, SocialPlatform) else str(platform).lower().strip()
    shared = (shared_content_type or "post").lower().strip()
    items = media_items or []
    img_count = sum(1 for m in items if m.get("media_type") == "image")
    media_count = len(items)

    if shared == "text":
        if plat in {
            SocialPlatform.FACEBOOK.value,
            SocialPlatform.LINKEDIN.value,
            SocialPlatform.X.value,
            SocialPlatform.TELEGRAM.value,
            SocialPlatform.WHATSAPP.value,
        }:
            return "text", True, None
        if plat == SocialPlatform.INSTAGRAM.value:
            return None, False, "Instagram requires at least 1 image or video and does not support text-only posts."
        if plat == SocialPlatform.YOUTUBE.value:
            return None, False, "YouTube requires a video file; text-only posts have no official API."
        if plat == SocialPlatform.PINTEREST.value:
            return None, False, "Pinterest requires an image or video Pin."
        return None, False, f"Text posts are not supported on {plat}."

    if shared == "post":
        if plat == SocialPlatform.INSTAGRAM.value:
            return ("carousel" if media_count >= 2 else "post"), True, None
        if plat == SocialPlatform.FACEBOOK.value:
            return ("photo" if img_count > 0 or media_count > 0 else "text"), True, None
        if plat == SocialPlatform.LINKEDIN.value:
            if any(m.get("media_type") == "document" for m in items):
                return "document", True, None
            return ("carousel" if img_count >= 2 else ("image" if img_count == 1 else "text")), True, None
        if plat == SocialPlatform.TELEGRAM.value:
            if any(m.get("media_type") == "document" for m in items):
                return "document", True, None
            if any(m.get("media_type") == "audio" for m in items):
                return "audio", True, None
            if any(m.get("media_type") == "video" for m in items) and media_count == 1:
                return "video", True, None
            if media_count >= 2:
                return "album", True, None
            return ("image" if img_count == 1 else "text"), True, None
        if plat == SocialPlatform.WHATSAPP.value:
            if any(m.get("media_type") == "document" for m in items):
                return "document", True, None
            if any(m.get("media_type") == "audio" for m in items):
                return "audio", True, None
            if any(m.get("media_type") == "video" for m in items):
                return "video", True, None
            return ("image" if img_count > 0 else "text"), True, None
        if plat == SocialPlatform.X.value:
            return "image", True, None
        if plat == SocialPlatform.PINTEREST.value:
            return "image_pin", True, None
        if plat == SocialPlatform.YOUTUBE.value:
            return None, False, "YouTube only accepts Video or Shorts; standalone images are not supported."
        return None, False, f"Image post is not supported on {plat}."

    if shared == "reel":
        if plat == SocialPlatform.INSTAGRAM.value:
            return "reel", True, None
        if plat == SocialPlatform.FACEBOOK.value:
            return "reel", True, None
        if plat == SocialPlatform.YOUTUBE.value:
            return "shorts", True, None
        if plat == SocialPlatform.LINKEDIN.value:
            return "video", True, None
        if plat == SocialPlatform.X.value:
            return "video", True, None
        if plat == SocialPlatform.PINTEREST.value:
            return "video_pin", True, None
        if plat in (SocialPlatform.WHATSAPP.value, SocialPlatform.TELEGRAM.value):
            return None, False, f"Reel format is not supported by the official {plat.title()} API."
        return None, False, f"Reel format is not supported on {plat}."

    if shared == "story":
        if plat == SocialPlatform.INSTAGRAM.value:
            return "story", True, None
        if plat == SocialPlatform.FACEBOOK.value:
            return "story", True, None
        return None, False, f"Story format is not supported by the official {plat.title()} API."

    if shared == "video":
        if plat == SocialPlatform.INSTAGRAM.value:
            return "reel", True, None
        if plat == SocialPlatform.FACEBOOK.value:
            return "video", True, None
        if plat == SocialPlatform.YOUTUBE.value:
            return "video", True, None
        if plat == SocialPlatform.LINKEDIN.value:
            return "video", True, None
        if plat == SocialPlatform.X.value:
            return "video", True, None
        if plat == SocialPlatform.PINTEREST.value:
            return "video_pin", True, None
        if plat in (SocialPlatform.TELEGRAM.value, SocialPlatform.WHATSAPP.value):
            return "video", True, None
        return None, False, f"Video format is not supported on {plat}."

    return None, False, f"Unknown shared content type '{shared}'."
