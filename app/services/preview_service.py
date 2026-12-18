from typing import Any

from app.core.capabilities import build_account_capabilities
from app.core.config import Settings, get_settings
from app.core.constants import PLATFORM_CAPABILITIES
from app.enums.media import MediaType
from app.enums.social import SocialPlatform
from app.integrations.instagram.adapter import (
    _compose_caption_with_hashtags,
    build_instagram_capabilities,
)
from app.integrations.registry import get_social_adapter
from app.schemas.post import MediaPreviewItem, PlatformPreviewOut
from app.services.storage_service import R2StorageService


class PreviewService:
    """Builds structured platform-specific preview data and validation diagnostics."""

    def __init__(
        self,
        settings: Settings | None = None,
        storage: R2StorageService | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.storage = storage or R2StorageService(self.settings)

    def validate_variant(
        self,
        *,
        variant: dict[str, Any],
        account: dict[str, Any],
        media_items: list[dict[str, Any]],
    ) -> tuple[bool, list[str], list[str]]:
        adapter = get_social_adapter(variant["platform"], settings=self.settings)
        errors, warnings = adapter.validate_post(
            variant=variant,
            media_items=media_items,
            account=account,
        )
        return len(errors) == 0, errors, warnings

    async def build_preview(
        self,
        *,
        variant: dict[str, Any],
        account: dict[str, Any],
        media_items: list[dict[str, Any]],
        cover_media: dict[str, Any] | None = None,
    ) -> PlatformPreviewOut:
        platform = SocialPlatform(variant["platform"])
        caps = PLATFORM_CAPABILITIES[platform]
        adapter = get_social_adapter(platform, settings=self.settings)

        is_valid, errors, warnings = self.validate_variant(
            variant=variant, account=account, media_items=media_items
        )

        media_preview_urls: list[str] = []
        media_dimensions: list[dict[str, int | None]] = []
        preview_items: list[MediaPreviewItem] = []

        for item in media_items:
            preview_url = None
            original_url = None
            thumb_url = None
            needs_ig_jpeg = (
                platform == SocialPlatform.INSTAGRAM
                and item.get("media_type") == MediaType.IMAGE.value
                and item.get("mime_type") != "image/jpeg"
                and item.get("purpose") != "edited_variant"
            )
            variant_kind = (
                "edited_variant"
                if item.get("purpose") == "edited_variant"
                else (
                    "platform_jpeg_derivative"
                    if needs_ig_jpeg and item.get("processed_key")
                    else "original"
                )
            )
            if self.storage.is_configured():
                preview_key = (
                    item["processed_key"]
                    if variant_kind == "platform_jpeg_derivative" and item.get("processed_key")
                    else item.get("object_key")
                )
                orig_key = item.get("object_key")
                if preview_key and item.get("status") == "ready":
                    preview_url = await self.storage.create_presigned_get_url(
                        object_key=preview_key, expires_in=900
                    )
                if orig_key and item.get("status") == "ready":
                    original_url = (
                        preview_url
                        if orig_key == preview_key
                        else await self.storage.create_presigned_get_url(
                            object_key=orig_key, expires_in=900
                        )
                    )
                if item.get("thumbnail_key"):
                    thumb_url = await self.storage.create_presigned_get_url(
                        object_key=item["thumbnail_key"], expires_in=900
                    )
            if preview_url:
                media_preview_urls.append(preview_url)
            media_dimensions.append({"width": item.get("width"), "height": item.get("height")})
            preview_items.append(
                MediaPreviewItem(
                    id=str(item["_id"]),
                    media_type=MediaType(item["media_type"]),
                    mime_type=(
                        "image/jpeg"
                        if variant_kind == "platform_jpeg_derivative"
                        else item["mime_type"]
                    ),
                    preview_url=preview_url,
                    original_url=original_url,
                    thumbnail_url=thumb_url,
                    variant_kind=variant_kind,
                    width=item.get("width"),
                    height=item.get("height"),
                    duration_seconds=item.get("duration_seconds"),
                    file_size_bytes=(
                        item.get("processed_size_bytes")
                        if variant_kind == "platform_jpeg_derivative" and item.get("processed_size_bytes")
                        else item.get("file_size_bytes")
                    ),
                )
            )

        cover_preview_url: str | None = None
        if (
            cover_media
            and cover_media.get("status") == "ready"
            and self.storage.is_configured()
        ):
            cover_key = cover_media.get("object_key") or cover_media.get("processed_key")
            if cover_key:
                cover_preview_url = await self.storage.create_presigned_get_url(
                    object_key=cover_key, expires_in=900
                )

        caption = variant.get("caption") or ""
        hashtags = variant.get("hashtags", [])
        primary_media_type = MediaType(media_items[0]["media_type"]) if media_items else None
        manual_share = None
        if not is_valid:
            manual_share = adapter.build_manual_share_data(
                snapshot={
                    "caption": caption,
                    "title": variant.get("title"),
                    "hashtags": hashtags,
                    "media": [{"download_url": u} for u in media_preview_urls],
                },
                reason="; ".join(errors),
            )

        post_format = str(variant.get("post_format") or "post").lower().strip()
        if post_format not in ("post", "reel", "story"):
            post_format = "post"
        content_type = str(variant.get("content_type") or post_format).lower().strip()
        scopes = {str(s) for s in (account.get("scopes") or []) if s}
        first_comment_supported = (
            (
                platform == SocialPlatform.INSTAGRAM
                and post_format in ("post", "reel")
                and (
                    not scopes
                    or bool(
                        scopes.intersection(
                            {"instagram_manage_comments", "instagram_business_manage_comments"}
                        )
                    )
                )
            )
            or (
                platform == SocialPlatform.FACEBOOK
                and content_type != "story"
                and (not scopes or "pages_manage_engagement" in scopes)
            )
        )
        location_id = variant.get("location_id")
        location_supported = (
            platform in (SocialPlatform.INSTAGRAM, SocialPlatform.FACEBOOK)
            and content_type != "story"
            and bool(location_id and str(location_id).strip().isdigit())
        )
        ig_caps = (
            build_instagram_capabilities(account)
            if platform == SocialPlatform.INSTAGRAM
            else None
        )
        acct_caps = build_account_capabilities(account, settings=self.settings)
        if platform in (
            SocialPlatform.INSTAGRAM,
            SocialPlatform.FACEBOOK,
            SocialPlatform.LINKEDIN,
            SocialPlatform.X,
        ):
            char_count = len(_compose_caption_with_hashtags(caption, hashtags))
        else:
            char_count = len(caption)

        return PlatformPreviewOut(
            variant_id=str(variant["_id"]),
            platform=platform,
            content_type=content_type,
            connected_account={
                "id": str(account["_id"]),
                "platform": account["platform"],
                "account_type": account["account_type"],
                "username": account["username"],
                "display_name": account["display_name"],
                "profile_image_url": account.get("profile_image_url"),
                "status": account["status"],
                "instagram_capabilities": ig_caps,
                "account_capabilities": acct_caps,
            },
            profile_image=account.get("profile_image_url"),
            username=account["username"],
            caption=caption,
            title=variant.get("title"),
            hashtags=hashtags,
            tags=variant.get("tags", []),
            alt_text=variant.get("alt_text"),
            call_to_action=variant.get("call_to_action"),
            privacy_status=variant.get("privacy_status"),
            post_format=post_format,
            first_comment=variant.get("first_comment"),
            location=variant.get("location"),
            location_id=location_id,
            share_to_feed=bool(variant.get("share_to_feed", True)),
            collaborators=list(variant.get("collaborators") or []),
            is_ai_generated=bool(variant.get("is_ai_generated", False)),
            disable_comments=bool(variant.get("disable_comments", False)),
            hide_like_and_view_counts=bool(variant.get("hide_like_and_view_counts", False)),
            thumb_offset_ms=variant.get("thumb_offset_ms"),
            cover_media_id=(
                str(variant["cover_media_id"]) if variant.get("cover_media_id") else None
            ),
            cover_preview_url=cover_preview_url,
            media_alt_texts=dict(variant.get("media_alt_texts") or {}),
            first_comment_supported=first_comment_supported,
            location_supported=location_supported,
            instagram_capabilities=ig_caps,
            account_capabilities=acct_caps,
            link_url=variant.get("link_url"),
            board_id=variant.get("board_id"),
            board_section_id=variant.get("board_section_id"),
            category_id=variant.get("category_id"),
            default_language=variant.get("default_language"),
            recording_date=variant.get("recording_date"),
            playlist_id=variant.get("playlist_id"),
            made_for_kids=variant.get("made_for_kids"),
            embeddable=bool(variant.get("embeddable", True)),
            public_stats_viewable=bool(variant.get("public_stats_viewable", True)),
            license=variant.get("license"),
            visibility=variant.get("visibility"),
            disable_reshare=bool(variant.get("disable_reshare", False)),
            reply_settings=variant.get("reply_settings"),
            platform_settings=dict(variant.get("platform_settings") or {}),
            media_preview_urls=media_preview_urls,
            media_type=primary_media_type,
            media_dimensions=media_dimensions,
            media_items=preview_items,
            character_count=char_count,
            platform_character_limit=caps.max_text_length,
            validation_warnings=warnings,
            validation_errors=errors,
            publishing_eligible=is_valid and bool(variant.get("enabled", True)),
            unsupported_feature_info=list(caps.unsupported_notes),
            manual_share_fallback=manual_share,
        )
