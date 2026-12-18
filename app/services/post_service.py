import re
from typing import Any

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase

from app.core.capabilities import resolve_platform_content_type
from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictException, ValidationException, VersionConflictException
from app.core.permissions import assert_resource_owner
from app.enums.post import PostStatus
from app.enums.social import AccountType, SocialPlatform
from app.repositories.media_repository import MediaRepository
from app.repositories.misc_repository import ActivityLogRepository
from app.repositories.post_repository import PostRepository, PostVariantRepository
from app.repositories.publishing_repository import ScheduledPostRepository
from app.repositories.social_repository import SocialAccountRepository
from app.schemas.post import (
    CreatePostRequest,
    GenerateAIContentRequest,
    PlatformPreviewOut,
    PostOut,
    PostVariantOut,
    RegenerateVariantRequest,
    UpdatePostRequest,
    UpdateVariantRequest,
)
from app.services.ai_service import AIService
from app.services.preview_service import PreviewService
from app.utils.pagination import build_page_meta


def _default_privacy_status(platform: str | SocialPlatform) -> str | None:
    plat_val = platform.value if isinstance(platform, SocialPlatform) else str(platform)
    return "private" if plat_val == SocialPlatform.YOUTUBE.value else None


def _default_content_type(
    platform: str | SocialPlatform,
    post_format: str | None = None,
    media_items: list[dict[str, Any]] | None = None,
) -> str:
    plat_val = platform.value if isinstance(platform, SocialPlatform) else str(platform)
    fmt = (post_format or "post").lower().strip()
    items = media_items or []
    has_video = any(m.get("media_type") == "video" for m in items)
    img_count = sum(1 for m in items if m.get("media_type") == "image")

    if plat_val == SocialPlatform.INSTAGRAM.value:
        if fmt in ("reel", "story"):
            return fmt
        return "carousel" if len(items) >= 2 else "post"
    if plat_val == SocialPlatform.FACEBOOK.value:
        if fmt in ("text", "photo", "video", "reel", "story"):
            return fmt
        return "video" if has_video else ("photo" if img_count > 0 else "text")
    if plat_val == SocialPlatform.YOUTUBE.value:
        return "shorts" if fmt == "shorts" else "video"
    if plat_val == SocialPlatform.LINKEDIN.value:
        if fmt in ("text", "image", "carousel", "video", "document"):
            return fmt
        return "video" if has_video else ("carousel" if img_count >= 2 else ("image" if img_count == 1 else "text"))
    if plat_val == SocialPlatform.X.value:
        if fmt in ("text", "image", "video"):
            return fmt
        return "video" if has_video else ("image" if img_count > 0 else "text")
    if plat_val == SocialPlatform.PINTEREST.value:
        if fmt in ("image_pin", "video_pin"):
            return fmt
        return "video_pin" if has_video else "image_pin"
    if plat_val == SocialPlatform.WHATSAPP.value:
        if fmt in ("message", "text", "image", "video", "document", "audio", "template"):
            return fmt
        if any(m.get("media_type") == "document" for m in items):
            return "document"
        if any(m.get("media_type") == "audio" for m in items):
            return "audio"
        if has_video:
            return "video"
        return "image" if img_count > 0 else "text"
    if plat_val == SocialPlatform.TELEGRAM.value:
        if fmt in ("text", "image", "album", "video", "document", "audio", "animation"):
            return fmt
        if any(m.get("media_type") == "document" for m in items):
            return "document"
        if any(m.get("media_type") == "audio" for m in items):
            return "audio"
        if len(items) >= 2:
            return "album"
        if has_video:
            return "video"
        return "image" if img_count == 1 else "text"
    return fmt


def _variant_doc_to_out(doc: dict[str, Any]) -> PostVariantOut:
    return PostVariantOut(
        id=str(doc["_id"]),
        post_id=str(doc["post_id"]),
        social_account_id=str(doc["social_account_id"]),
        platform=SocialPlatform(doc["platform"]),
        account_type=AccountType(doc["account_type"]),
        content_type=doc.get("content_type") or _default_content_type(doc["platform"], doc.get("post_format")),
        caption=doc.get("caption", ""),
        title=doc.get("title"),
        hashtags=doc.get("hashtags", []),
        tags=doc.get("tags", []),
        alt_text=doc.get("alt_text"),
        call_to_action=doc.get("call_to_action"),
        privacy_status=doc.get("privacy_status"),
        recipient_phone=doc.get("recipient_phone"),
        template_name=doc.get("template_name"),
        template_language=doc.get("template_language"),
        template_components=list(doc.get("template_components") or []),
        whatsapp_consent_confirmed=bool(doc.get("whatsapp_consent_confirmed", False)),
        whatsapp_window_confirmed=bool(doc.get("whatsapp_window_confirmed", False)),
        parse_mode=doc.get("parse_mode"),
        post_format=doc.get("post_format", "post"),
        first_comment=doc.get("first_comment"),
        location=doc.get("location"),
        location_id=doc.get("location_id"),
        share_to_feed=bool(doc.get("share_to_feed", True)),
        collaborators=list(doc.get("collaborators") or []),
        is_ai_generated=bool(doc.get("is_ai_generated", False)),
        disable_comments=bool(doc.get("disable_comments", False)),
        hide_like_and_view_counts=bool(doc.get("hide_like_and_view_counts", False)),
        thumb_offset_ms=doc.get("thumb_offset_ms"),
        cover_media_id=(str(doc["cover_media_id"]) if doc.get("cover_media_id") else None),
        media_alt_texts=dict(doc.get("media_alt_texts") or {}),
        link_url=doc.get("link_url"),
        board_id=doc.get("board_id"),
        board_section_id=doc.get("board_section_id"),
        category_id=doc.get("category_id"),
        default_language=doc.get("default_language"),
        recording_date=doc.get("recording_date"),
        playlist_id=doc.get("playlist_id"),
        made_for_kids=doc.get("made_for_kids"),
        embeddable=bool(doc.get("embeddable", True)),
        public_stats_viewable=bool(doc.get("public_stats_viewable", True)),
        license=doc.get("license"),
        visibility=doc.get("visibility"),
        disable_reshare=bool(doc.get("disable_reshare", False)),
        reply_settings=doc.get("reply_settings"),
        platform_settings=dict(doc.get("platform_settings") or {}),
        media_ids=[str(m) for m in doc.get("media_ids", [])],
        enabled=bool(doc.get("enabled", True)),
        ai_generated=bool(doc.get("ai_generated", False)),
        is_valid=bool(doc.get("is_valid", False)),
        validation_errors=doc.get("validation_errors", []),
        validation_warnings=doc.get("validation_warnings", []),
        updated_at=doc["updated_at"],
    )


def _post_doc_to_out(doc: dict[str, Any], variants: list[dict[str, Any]]) -> PostOut:
    return PostOut(
        id=str(doc["_id"]),
        user_id=str(doc["user_id"]),
        title=doc.get("title"),
        description=doc.get("description", ""),
        status=PostStatus(doc["status"]),
        version=int(doc.get("version", 1)),
        confirmed_version=doc.get("confirmed_version"),
        confirmed_at=doc.get("confirmed_at"),
        media_ids=[str(m) for m in doc.get("media_ids", [])],
        target_account_ids=[str(a) for a in doc.get("target_account_ids", [])],
        preferred_language=doc.get("preferred_language", "en"),
        tone=doc.get("tone", "professional"),
        target_audience=doc.get("target_audience"),
        keywords=doc.get("keywords", []),
        call_to_action=doc.get("call_to_action"),
        shared_content_type=doc.get("shared_content_type"),
        post_format=doc.get("post_format", "post"),
        first_comment=doc.get("first_comment"),
        location=doc.get("location"),
        location_id=doc.get("location_id"),
        share_to_feed=bool(doc.get("share_to_feed", True)),
        collaborators=list(doc.get("collaborators") or []),
        is_ai_generated=bool(doc.get("is_ai_generated", False)),
        disable_comments=bool(doc.get("disable_comments", False)),
        hide_like_and_view_counts=bool(doc.get("hide_like_and_view_counts", False)),
        thumb_offset_ms=doc.get("thumb_offset_ms"),
        cover_media_id=(str(doc["cover_media_id"]) if doc.get("cover_media_id") else None),
        media_alt_texts=dict(doc.get("media_alt_texts") or {}),
        media_edits=dict(doc.get("media_edits") or {}),
        platform_configs=dict(doc.get("platform_configs") or {}),
        scheduled_at=doc.get("scheduled_at"),
        published_at=doc.get("published_at"),
        variants=[_variant_doc_to_out(v) for v in variants],
        created_at=doc["created_at"],
        updated_at=doc["updated_at"],
    )


class PostService:
    """Draft lifecycle, ownership validation, AI generation integration, variants, and previews."""

    def __init__(
        self,
        db: AsyncDatabase,
        settings: Settings | None = None,
    ) -> None:
        self.db = db
        self.settings = settings or get_settings()
        self.posts = PostRepository(db)
        self.variants = PostVariantRepository(db)
        self.media_repo = MediaRepository(db)
        self.accounts = SocialAccountRepository(db)
        self.scheduled_posts = ScheduledPostRepository(db)
        self.activity_logs = ActivityLogRepository(db)
        self.preview_service = PreviewService(self.settings)
        self.ai_service = AIService(db, self.settings)

    async def _validate_owned_media(
        self, user_id: ObjectId, media_ids: list[str]
    ) -> list[dict[str, Any]]:
        if not media_ids:
            return []
        unique_ids = list(dict.fromkeys(media_ids))
        docs = await self.media_repo.find_many_owned(user_id, unique_ids)
        if len(docs) != len(unique_ids):
            raise ValidationException(
                message="One or more media items were not found or do not belong to you."
            )
        by_id = {str(d["_id"]): d for d in docs}
        return [by_id[mid] for mid in unique_ids]

    async def _validate_owned_accounts(
        self, user_id: ObjectId, account_ids: list[str]
    ) -> list[dict[str, Any]]:
        if not account_ids:
            return []
        unique_ids = list(dict.fromkeys(account_ids))
        docs = await self.accounts.find_many_owned(user_id, unique_ids)
        if len(docs) != len(unique_ids):
            raise ValidationException(
                message="One or more social accounts were not found or do not belong to you."
            )
        by_id = {str(d["_id"]): d for d in docs}
        return [by_id[aid] for aid in unique_ids]

    async def _sync_variants_for_post(
        self,
        *,
        user_id: ObjectId,
        post: dict[str, Any],
        accounts: list[dict[str, Any]],
        media_items: list[dict[str, Any]],
        replace_variant_media: bool = False,
        force_post_format_sync: bool = False,
        sync_fields_from_post: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        sync_fields = sync_fields_from_post or set()
        existing = await self.variants.list_for_post(user_id, post["_id"])
        existing_by_acct = {str(v["social_account_id"]): v for v in existing}
        target_ids = {str(a["_id"]) for a in accounts}

        # Remove deselected account variants
        for acct_id_str, variant_doc in existing_by_acct.items():
            if acct_id_str not in target_ids:
                await self.variants.delete_owned_by_id(variant_doc["_id"], user_id)

        synced: list[dict[str, Any]] = []
        post_media_oids = [m["_id"] for m in media_items]
        post_media_map = {str(m["_id"]): m for m in media_items}

        extra_variant_mids = {
            str(mid)
            for v in existing_by_acct.values()
            for mid in (v.get("media_ids") or [])
            if str(mid) not in post_media_map
        }
        platform_configs: dict[str, dict[str, Any]] = dict(post.get("platform_configs") or {})
        for loop_cfg in platform_configs.values():
            if isinstance(loop_cfg, dict):
                for mid in loop_cfg.get("media_ids") or []:
                    if str(mid) not in post_media_map:
                        extra_variant_mids.add(str(mid))
        if extra_variant_mids:
            extra_docs = await self.media_repo.find_many_owned(user_id, list(extra_variant_mids))
            for d in extra_docs:
                post_media_map[str(d["_id"])] = d

        for account in accounts:
            acct_id_str = str(account["_id"])
            prev = existing_by_acct.get(acct_id_str)
            plat_val = account["platform"]
            acct_p_cfg = platform_configs.get(plat_val)
            p_cfg: dict[str, Any] | None = acct_p_cfg if isinstance(acct_p_cfg, dict) else None

            if p_cfg and isinstance(p_cfg.get("media_ids"), list):
                v_media_oids = [
                    post_media_map[str(m)]["_id"]
                    for m in p_cfg["media_ids"]
                    if str(m) in post_media_map
                ]
            elif prev and not replace_variant_media and prev.get("media_ids") is not None:
                v_media_oids = [m for m in prev.get("media_ids", []) if str(m) in post_media_map]
            else:
                v_media_oids = post_media_oids
            v_media_items = [
                post_media_map[str(mid)] for mid in v_media_oids if str(mid) in post_media_map
            ]

            post_fmt = post.get("post_format", "post")
            is_ig = plat_val == SocialPlatform.INSTAGRAM.value
            is_fb = plat_val == SocialPlatform.FACEBOOK.value

            def _pick(
                field: str,
                fallback: Any = None,
                prev_doc: dict[str, Any] | None = prev,
                cfg_doc: dict[str, Any] | None = p_cfg,
            ) -> Any:
                if cfg_doc and field in cfg_doc:
                    return cfg_doc[field]
                if field in sync_fields or not prev_doc:
                    return post.get(field, fallback)
                val = prev_doc.get(field)
                return post.get(field, fallback) if val is None else val

            shared_ct = post.get("shared_content_type")
            synced_ct, is_supported_ct, _ct_reason = (
                resolve_platform_content_type(shared_ct, plat_val, v_media_items)
                if shared_ct
                else (None, True, None)
            )
            resolved_content_type = (
                (p_cfg.get("content_type") if p_cfg else None)
                or (synced_ct if is_supported_ct else shared_ct)
                or (prev.get("content_type") if prev and not force_post_format_sync else None)
                or _default_content_type(plat_val, post_fmt if (is_ig or is_fb) else None, v_media_items)
            )
            ig_only_default_fmt = (
                (
                    str(p_cfg["post_format"])
                    if p_cfg and p_cfg.get("post_format")
                    else (
                        resolved_content_type
                        if resolved_content_type in ("reel", "story")
                        else post_fmt
                    )
                )
                if is_ig
                else "post"
            )
            resolved_caption = (
                str(p_cfg.get("caption", ""))
                if (p_cfg and "caption" in p_cfg and not (prev and prev.get("ai_generated")))
                else (
                    post.get("description", "")
                    if "description" in sync_fields and not (prev and prev.get("ai_generated"))
                    else (prev.get("caption", post.get("description", "")) if prev else post.get("description", ""))
                )
            )
            resolved_title = (
                p_cfg.get("title")
                if (p_cfg and "title" in p_cfg)
                else _pick("title")
            )

            base_data: dict[str, Any] = {
                "platform": plat_val,
                "account_type": account["account_type"],
                "content_type": resolved_content_type,
                "caption": resolved_caption,
                "title": resolved_title,
                "hashtags": (
                    list(p_cfg.get("hashtags") or [])
                    if (p_cfg and "hashtags" in p_cfg)
                    else (prev.get("hashtags", []) if prev else [])
                ),
                "tags": (
                    list(p_cfg.get("tags") or [])
                    if (p_cfg and "tags" in p_cfg)
                    else (prev.get("tags", []) if prev else [])
                ),
                "alt_text": (
                    p_cfg.get("alt_text")
                    if (p_cfg and "alt_text" in p_cfg)
                    else (_pick("alt_text") if not is_ig else (prev.get("alt_text") if prev else None))
                ),
                "call_to_action": (
                    None
                    if is_ig
                    else (p_cfg.get("call_to_action") if p_cfg and "call_to_action" in p_cfg else _pick("call_to_action"))
                ),
                "privacy_status": (
                    p_cfg.get("privacy_status")
                    if (p_cfg and "privacy_status" in p_cfg)
                    else (
                        prev.get("privacy_status")
                        if prev
                        else _default_privacy_status(plat_val)
                    )
                ),
                "recipient_phone": p_cfg.get("recipient_phone") if (p_cfg and "recipient_phone" in p_cfg) else (prev.get("recipient_phone") if prev else None),
                "template_name": p_cfg.get("template_name") if (p_cfg and "template_name" in p_cfg) else (prev.get("template_name") if prev else None),
                "template_language": p_cfg.get("template_language") if (p_cfg and "template_language" in p_cfg) else (prev.get("template_language") if prev else None),
                "template_components": list(p_cfg.get("template_components") or []) if (p_cfg and "template_components" in p_cfg) else (list(prev.get("template_components") or []) if prev else []),
                "whatsapp_consent_confirmed": bool(p_cfg.get("whatsapp_consent_confirmed", False)) if (p_cfg and "whatsapp_consent_confirmed" in p_cfg) else (bool(prev.get("whatsapp_consent_confirmed", False)) if prev else False),
                "whatsapp_window_confirmed": bool(p_cfg.get("whatsapp_window_confirmed", False)) if (p_cfg and "whatsapp_window_confirmed" in p_cfg) else (bool(prev.get("whatsapp_window_confirmed", False)) if prev else False),
                "parse_mode": p_cfg.get("parse_mode") if (p_cfg and "parse_mode" in p_cfg) else (prev.get("parse_mode") if prev else None),
                "post_format": (
                    ig_only_default_fmt
                    if (not prev or force_post_format_sync or (is_ig and p_cfg and ("content_type" in p_cfg or "post_format" in p_cfg)))
                    else prev.get("post_format", ig_only_default_fmt)
                ),
                "first_comment": (
                    _pick("first_comment")
                    if (is_ig or is_fb)
                    else (prev.get("first_comment") if prev else None)
                ),
                "location": (
                    _pick("location")
                    if (is_ig or is_fb)
                    else (prev.get("location") if prev else None)
                ),
                "location_id": (
                    _pick("location_id")
                    if (is_ig or is_fb)
                    else (prev.get("location_id") if prev else None)
                ),
                "share_to_feed": (
                    bool(
                        post.get("share_to_feed", True)
                        if ("share_to_feed" in sync_fields or not prev)
                        else prev.get("share_to_feed", post.get("share_to_feed", True))
                    )
                    if is_ig
                    else True
                ),
                "collaborators": (
                    list(
                        (post.get("collaborators") or [])
                        if ("collaborators" in sync_fields or not prev)
                        else ((prev.get("collaborators") if prev.get("collaborators") is not None else post.get("collaborators")) or [])
                    )
                    if is_ig
                    else []
                ),
                "is_ai_generated": (
                    bool(
                        post.get("is_ai_generated", False)
                        if ("is_ai_generated" in sync_fields or not prev)
                        else prev.get("is_ai_generated", post.get("is_ai_generated", False))
                    )
                    if is_ig
                    else False
                ),
                "disable_comments": (
                    bool(
                        post.get("disable_comments", False)
                        if ("disable_comments" in sync_fields or not prev)
                        else prev.get("disable_comments", post.get("disable_comments", False))
                    )
                    if is_ig
                    else False
                ),
                "hide_like_and_view_counts": (
                    bool(
                        post.get("hide_like_and_view_counts", False)
                        if ("hide_like_and_view_counts" in sync_fields or not prev)
                        else prev.get("hide_like_and_view_counts", post.get("hide_like_and_view_counts", False))
                    )
                    if is_ig
                    else False
                ),
                "thumb_offset_ms": (
                    (
                        post.get("thumb_offset_ms")
                        if ("thumb_offset_ms" in sync_fields or not prev)
                        else prev.get("thumb_offset_ms", post.get("thumb_offset_ms"))
                    )
                    if is_ig
                    else (prev.get("thumb_offset_ms") if prev else None)
                ),
                "cover_media_id": (
                    (
                        post.get("cover_media_id")
                        if ("cover_media_id" in sync_fields or not prev)
                        else prev.get("cover_media_id", post.get("cover_media_id"))
                    )
                    if is_ig
                    else (prev.get("cover_media_id") if prev else None)
                ),
                "media_alt_texts": (
                    dict(
                        (post.get("media_alt_texts") or {})
                        if ("media_alt_texts" in sync_fields or not prev)
                        else ((prev.get("media_alt_texts") if prev.get("media_alt_texts") is not None else post.get("media_alt_texts")) or {})
                    )
                    if is_ig
                    else (dict(prev.get("media_alt_texts") or {}) if prev else {})
                ),
                "link_url": p_cfg.get("link_url") if (p_cfg and "link_url" in p_cfg) else (prev.get("link_url") if prev else None),
                "board_id": p_cfg.get("board_id") if (p_cfg and "board_id" in p_cfg) else (prev.get("board_id") if prev else None),
                "board_section_id": p_cfg.get("board_section_id") if (p_cfg and "board_section_id" in p_cfg) else (prev.get("board_section_id") if prev else None),
                "category_id": p_cfg.get("category_id") if (p_cfg and "category_id" in p_cfg) else (prev.get("category_id") if prev else None),
                "default_language": p_cfg.get("default_language") if (p_cfg and "default_language" in p_cfg) else (prev.get("default_language") if prev else None),
                "recording_date": p_cfg.get("recording_date") if (p_cfg and "recording_date" in p_cfg) else (prev.get("recording_date") if prev else None),
                "playlist_id": p_cfg.get("playlist_id") if (p_cfg and "playlist_id" in p_cfg) else (prev.get("playlist_id") if prev else None),
                "made_for_kids": p_cfg.get("made_for_kids") if (p_cfg and "made_for_kids" in p_cfg) else (prev.get("made_for_kids") if prev else None),
                "embeddable": bool(p_cfg.get("embeddable", True)) if (p_cfg and "embeddable" in p_cfg) else (bool(prev.get("embeddable", True)) if prev else True),
                "public_stats_viewable": bool(p_cfg.get("public_stats_viewable", True)) if (p_cfg and "public_stats_viewable" in p_cfg) else (bool(prev.get("public_stats_viewable", True)) if prev else True),
                "license": p_cfg.get("license") if (p_cfg and "license" in p_cfg) else (prev.get("license") if prev else None),
                "visibility": p_cfg.get("visibility") if (p_cfg and "visibility" in p_cfg) else (prev.get("visibility") if prev else None),
                "disable_reshare": bool(p_cfg.get("disable_reshare", False)) if (p_cfg and "disable_reshare" in p_cfg) else (bool(prev.get("disable_reshare", False)) if prev else False),
                "reply_settings": p_cfg.get("reply_settings") if (p_cfg and "reply_settings" in p_cfg) else (prev.get("reply_settings") if prev else None),
                "platform_settings": dict(p_cfg.get("platform_settings") or {}) if (p_cfg and "platform_settings" in p_cfg) else (dict(prev.get("platform_settings") or {}) if prev else {}),
                "media_ids": v_media_oids,
                "enabled": prev.get("enabled", True) if prev else True,
                "ai_generated": prev.get("ai_generated", False) if prev else False,
            }
            is_valid, errs, warns = self.preview_service.validate_variant(
                variant=base_data, account=account, media_items=v_media_items
            )
            base_data["is_valid"] = is_valid
            base_data["validation_errors"] = errs
            base_data["validation_warnings"] = warns

            upserted = await self.variants.upsert_variant(
                user_id=user_id,
                post_id=post["_id"],
                social_account_id=account["_id"],
                data=base_data,
            )
            synced.append(upserted)
        return synced

    async def create_post(self, user_id: ObjectId, payload: CreatePostRequest) -> PostOut:
        media_items = await self._validate_owned_media(user_id, payload.media_ids)
        accounts = await self._validate_owned_accounts(user_id, payload.target_account_ids)
        cover_oid: ObjectId | None = None
        if payload.cover_media_id:
            cover_docs = await self._validate_owned_media(user_id, [payload.cover_media_id])
            cover_oid = cover_docs[0]["_id"] if cover_docs else None

        post_doc = await self.posts.insert_one(
            {
                "user_id": user_id,
                "title": payload.title,
                "description": payload.description,
                "status": PostStatus.DRAFT,
                "version": 1,
                "confirmed_version": None,
                "confirmed_at": None,
                "media_ids": [m["_id"] for m in media_items],
                "target_account_ids": [a["_id"] for a in accounts],
                "preferred_language": payload.preferred_language,
                "tone": payload.tone,
                "target_audience": payload.target_audience,
                "keywords": payload.keywords,
                "call_to_action": payload.call_to_action,
                "shared_content_type": payload.shared_content_type,
                "post_format": payload.post_format,
                "first_comment": payload.first_comment,
                "location": payload.location,
                "location_id": payload.location_id,
                "share_to_feed": payload.share_to_feed,
                "collaborators": payload.collaborators,
                "is_ai_generated": payload.is_ai_generated,
                "disable_comments": payload.disable_comments,
                "hide_like_and_view_counts": payload.hide_like_and_view_counts,
                "thumb_offset_ms": payload.thumb_offset_ms,
                "cover_media_id": cover_oid,
                "media_alt_texts": payload.media_alt_texts,
                "media_edits": payload.media_edits,
                "platform_configs": payload.platform_configs,
                "scheduled_at": None,
                "published_at": None,
                "latest_operation_id": None,
            }
        )
        variants = await self._sync_variants_for_post(
            user_id=user_id, post=post_doc, accounts=accounts, media_items=media_items
        )
        await self.activity_logs.record(
            user_id=user_id,
            action="post.created",
            resource_type="post",
            resource_id=str(post_doc["_id"]),
        )
        return _post_doc_to_out(post_doc, variants)

    async def list_posts(
        self,
        user_id: ObjectId,
        *,
        page: int = 1,
        page_size: int = 20,
        status: PostStatus | None = None,
        search: str | None = None,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {"user_id": user_id}
        if status:
            query["status"] = status.value
        if search and search.strip():
            escaped = re.escape(search.strip()[:80])
            query["$or"] = [
                {"title": {"$regex": escaped, "$options": "i"}},
                {"description": {"$regex": escaped, "$options": "i"}},
            ]

        docs, total = await self.posts.list_paginated(query, page=page, page_size=page_size)
        # Batch load variants in a single query to avoid N+1
        post_ids = [d["_id"] for d in docs]
        variants_map: dict[str, list[dict[str, Any]]] = {str(pid): [] for pid in post_ids}
        if post_ids:
            all_variants = await self.variants.col.find(
                {"user_id": user_id, "post_id": {"$in": post_ids}}
            ).to_list(length=500)
            for v in all_variants:
                variants_map.setdefault(str(v["post_id"]), []).append(v)

        items = [
            _post_doc_to_out(d, variants_map.get(str(d["_id"]), [])).model_dump(mode="json")
            for d in docs
        ]
        return {
            "items": items,
            "pagination": build_page_meta(page=page, page_size=page_size, total=total).model_dump(),
        }

    async def get_post(self, user_id: ObjectId, post_id: str) -> PostOut:
        doc = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Post not found.")
        variants = await self.variants.list_for_post(user_id, checked["_id"])
        return _post_doc_to_out(checked, variants)

    async def update_post(
        self, user_id: ObjectId, post_id: str, payload: UpdatePostRequest
    ) -> PostOut:
        doc = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Post not found.")
        if checked["status"] in (PostStatus.PUBLISHING, PostStatus.PUBLISHED):
            raise ConflictException(
                message=f"Cannot edit a post in status '{checked['status']}'."
            )

        updates: dict[str, Any] = {}
        nullable_clearable = {
            "title",
            "target_audience",
            "call_to_action",
            "first_comment",
            "location",
            "location_id",
            "thumb_offset_ms",
        }
        sync_fields: set[str] = set()
        for field in (
            "title",
            "description",
            "preferred_language",
            "tone",
            "target_audience",
            "keywords",
            "call_to_action",
            "shared_content_type",
            "post_format",
            "first_comment",
            "location",
            "location_id",
            "share_to_feed",
            "collaborators",
            "is_ai_generated",
            "disable_comments",
            "hide_like_and_view_counts",
            "thumb_offset_ms",
            "media_alt_texts",
            "media_edits",
            "platform_configs",
        ):
            val = getattr(payload, field)
            if field in payload.model_fields_set and (val is not None or field in nullable_clearable):
                updates[field] = val
                sync_fields.add(field)

        if "cover_media_id" in payload.model_fields_set:
            if payload.cover_media_id:
                cover_docs = await self._validate_owned_media(user_id, [payload.cover_media_id])
                updates["cover_media_id"] = cover_docs[0]["_id"] if cover_docs else None
            else:
                updates["cover_media_id"] = None
            sync_fields.add("cover_media_id")

        media_ids = (
            payload.media_ids
            if payload.media_ids is not None
            else [str(m) for m in checked.get("media_ids", [])]
        )
        account_ids = (
            payload.target_account_ids
            if payload.target_account_ids is not None
            else [str(a) for a in checked.get("target_account_ids", [])]
        )
        media_items = await self._validate_owned_media(user_id, media_ids)
        accounts = await self._validate_owned_accounts(user_id, account_ids)

        if payload.media_ids is not None:
            updates["media_ids"] = [m["_id"] for m in media_items]
        if payload.target_account_ids is not None:
            updates["target_account_ids"] = [a["_id"] for a in accounts]

        updated = await self.posts.update_with_version_check(
            post_id=checked["_id"],
            user_id=user_id,
            expected_version=payload.version,
            updates=updates,
            invalidate_confirmation=True,
        )
        if updated is None:
            raise VersionConflictException()

        variants = await self._sync_variants_for_post(
            user_id=user_id,
            post=updated,
            accounts=accounts,
            media_items=media_items,
            replace_variant_media=payload.media_ids is not None,
            force_post_format_sync=payload.post_format is not None,
            sync_fields_from_post=sync_fields,
        )
        return _post_doc_to_out(updated, variants)

    async def delete_post(self, user_id: ObjectId, post_id: str) -> None:
        doc = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Post not found.")
        if checked["status"] == PostStatus.PUBLISHING:
            raise ConflictException(message="Cannot delete a post while publishing is active.")

        await self.scheduled_posts.cancel_active_for_post(user_id, checked["_id"])
        await self.variants.delete_for_post(user_id, checked["_id"])
        await self.posts.delete_owned_by_id(checked["_id"], user_id)
        await self.activity_logs.record(
            user_id=user_id,
            action="post.deleted",
            resource_type="post",
            resource_id=str(checked["_id"]),
        )

    async def duplicate_post(self, user_id: ObjectId, post_id: str) -> PostOut:
        doc = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Post not found.")
        orig_variants = await self.variants.list_for_post(user_id, checked["_id"])

        title = checked.get("title")
        new_title = f"{title} (Copy)" if title else None

        copy_doc = await self.posts.insert_one(
            {
                "user_id": user_id,
                "title": new_title,
                "description": checked.get("description", ""),
                "status": PostStatus.DRAFT,
                "version": 1,
                "confirmed_version": None,
                "confirmed_at": None,
                "media_ids": checked.get("media_ids", []),
                "target_account_ids": checked.get("target_account_ids", []),
                "preferred_language": checked.get("preferred_language", "en"),
                "tone": checked.get("tone", "professional"),
                "target_audience": checked.get("target_audience"),
                "keywords": checked.get("keywords", []),
                "call_to_action": checked.get("call_to_action"),
                "shared_content_type": checked.get("shared_content_type"),
                "post_format": checked.get("post_format", "post"),
                "first_comment": checked.get("first_comment"),
                "location": checked.get("location"),
                "location_id": checked.get("location_id"),
                "share_to_feed": bool(checked.get("share_to_feed", True)),
                "collaborators": list(checked.get("collaborators") or []),
                "is_ai_generated": bool(checked.get("is_ai_generated", False)),
                "disable_comments": bool(checked.get("disable_comments", False)),
                "hide_like_and_view_counts": bool(checked.get("hide_like_and_view_counts", False)),
                "thumb_offset_ms": checked.get("thumb_offset_ms"),
                "cover_media_id": checked.get("cover_media_id"),
                "media_alt_texts": dict(checked.get("media_alt_texts") or {}),
                "media_edits": dict(checked.get("media_edits") or {}),
                "platform_configs": dict(checked.get("platform_configs") or {}),
                "scheduled_at": None,
                "published_at": None,
                "latest_operation_id": None,
            }
        )

        copied_variants: list[dict[str, Any]] = []
        for v in orig_variants:
            v_copy = {
                k: val
                for k, val in v.items()
                if k not in ("_id", "post_id", "created_at", "updated_at")
            }
            upserted = await self.variants.upsert_variant(
                user_id=user_id,
                post_id=copy_doc["_id"],
                social_account_id=v["social_account_id"],
                data=v_copy,
            )
            copied_variants.append(upserted)

        return _post_doc_to_out(copy_doc, copied_variants)

    async def generate_content(
        self,
        user_id: ObjectId,
        post_id: str,
        payload: GenerateAIContentRequest | None = None,
    ) -> PostOut:
        doc = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Post not found.")
        if checked["status"] in (PostStatus.PUBLISHING, PostStatus.PUBLISHED):
            raise ConflictException(
                message=f"Cannot generate content while post status is '{checked['status']}'."
            )

        media_ids = (
            payload.media_ids
            if payload and payload.media_ids is not None
            else [str(m) for m in checked.get("media_ids", [])]
        )
        account_ids = (
            payload.target_account_ids
            if payload and payload.target_account_ids is not None
            else [str(a) for a in checked.get("target_account_ids", [])]
        )
        if not account_ids:
            raise ValidationException(message="Select at least one social media account first.")

        media_items = await self._validate_owned_media(user_id, media_ids)
        accounts = await self._validate_owned_accounts(user_id, account_ids)

        description = (
            payload.description
            if payload and payload.description is not None
            else checked.get("description", "")
        )
        language = (
            payload.preferred_language
            if payload and payload.preferred_language is not None
            else checked.get("preferred_language", "en")
        )
        tone = (
            payload.tone
            if payload and payload.tone is not None
            else checked.get("tone", "professional")
        )
        audience = (
            payload.target_audience
            if payload and payload.target_audience is not None
            else checked.get("target_audience")
        )
        keywords = (
            payload.keywords
            if payload and payload.keywords is not None
            else checked.get("keywords", [])
        )
        cta = (
            payload.call_to_action
            if payload and payload.call_to_action is not None
            else checked.get("call_to_action")
        )
        post_format = (
            payload.post_format
            if payload and payload.post_format is not None
            else checked.get("post_format", "post")
        )

        generated = await self.ai_service.generate_for_accounts(
            user_id=user_id,
            accounts=accounts,
            media_items=media_items,
            description=description,
            preferred_language=language,
            tone=tone,
            target_audience=audience,
            keywords=keywords,
            call_to_action=cta,
            post_format=post_format,
            platform_formats=(payload.platform_formats if payload else None),
        )

        # Update draft fields and bump version / clear any prior confirmation
        updated_post = await self.posts.update_with_version_check(
            post_id=checked["_id"],
            user_id=user_id,
            expected_version=int(checked.get("version", 1)),
            updates={
                "description": description,
                "media_ids": [m["_id"] for m in media_items],
                "target_account_ids": [a["_id"] for a in accounts],
                "preferred_language": language,
                "tone": tone,
                "target_audience": audience,
                "keywords": keywords,
                "call_to_action": cta,
                "post_format": post_format,
            },
            invalidate_confirmation=True,
        )
        if updated_post is None:
            raise VersionConflictException()

        existing_variants = await self.variants.list_for_post(user_id, updated_post["_id"])
        existing_by_acct = {str(v["social_account_id"]): v for v in existing_variants}
        target_acct_set = {str(a["_id"]) for a in accounts}
        for acct_id_str, old_var in existing_by_acct.items():
            if acct_id_str not in target_acct_set:
                await self.variants.delete_owned_by_id(old_var["_id"], user_id)

        saved_variants: list[dict[str, Any]] = []
        media_oids = [m["_id"] for m in media_items]
        media_map = {str(m["_id"]): m for m in media_items}
        extra_v_mids = {
            str(mid)
            for v in existing_by_acct.values()
            for mid in (v.get("media_ids") or [])
            if str(mid) not in media_map
        }
        if extra_v_mids:
            for d in await self.media_repo.find_many_owned(user_id, list(extra_v_mids)):
                media_map[str(d["_id"])] = d
        platform_formats = payload.platform_formats if payload and payload.platform_formats else {}
        for account in accounts:
            acct_id_str = str(account["_id"])
            prev = existing_by_acct.get(acct_id_str)
            gen_fields = generated.get(acct_id_str, {})
            variant_media_oids = (
                [m for m in prev.get("media_ids", []) if str(m) in media_map]
                if (prev and (payload is None or payload.media_ids is None) and prev.get("media_ids") is not None)
                else media_oids
            )
            v_media_items = [
                media_map[str(mid)] for mid in variant_media_oids if str(mid) in media_map
            ]
            plat_val = account["platform"]
            is_ig = plat_val == SocialPlatform.INSTAGRAM.value
            resolved_ctype = (
                platform_formats.get(plat_val)
                or (prev.get("content_type") if prev else None)
                or _default_content_type(plat_val, post_format if is_ig else None, v_media_items)
            )
            variant_data = {
                "platform": plat_val,
                "account_type": account["account_type"],
                "content_type": resolved_ctype,
                "caption": gen_fields.get("caption", ""),
                "title": gen_fields.get("title"),
                "hashtags": gen_fields.get("hashtags", []),
                "tags": gen_fields.get("tags", []),
                "alt_text": gen_fields.get("alt_text"),
                "call_to_action": None if is_ig else gen_fields.get("call_to_action", cta),
                "privacy_status": (
                    (prev.get("privacy_status") if prev and prev.get("privacy_status") else None)
                    or gen_fields.get("privacy_status")
                    or _default_privacy_status(plat_val)
                ),
                "post_format": (post_format if is_ig else (prev.get("post_format", "post") if prev else "post")),
                "first_comment": (
                    prev.get("first_comment")
                    if (prev and prev.get("first_comment") is not None)
                    else (updated_post.get("first_comment") if is_ig else None)
                ),
                "location": (
                    prev.get("location")
                    if (prev and prev.get("location") is not None)
                    else (updated_post.get("location") if is_ig else None)
                ),
                "location_id": (
                    prev.get("location_id")
                    if (prev and prev.get("location_id") is not None)
                    else (updated_post.get("location_id") if is_ig else None)
                ),
                "share_to_feed": (
                    bool(prev.get("share_to_feed", updated_post.get("share_to_feed", True)))
                    if prev
                    else (bool(updated_post.get("share_to_feed", True)) if is_ig else True)
                ),
                "collaborators": list(
                    (prev.get("collaborators") or [])
                    if (prev and prev.get("collaborators") is not None)
                    else ((updated_post.get("collaborators") or []) if is_ig else [])
                ),
                "is_ai_generated": bool(
                    prev.get("is_ai_generated", updated_post.get("is_ai_generated", False))
                    if prev
                    else (updated_post.get("is_ai_generated", False) if is_ig else False)
                ),
                "disable_comments": bool(
                    prev.get("disable_comments", updated_post.get("disable_comments", False))
                    if prev
                    else (updated_post.get("disable_comments", False) if is_ig else False)
                ),
                "hide_like_and_view_counts": bool(
                    prev.get(
                        "hide_like_and_view_counts",
                        updated_post.get("hide_like_and_view_counts", False),
                    )
                    if prev
                    else (updated_post.get("hide_like_and_view_counts", False) if is_ig else False)
                ),
                "thumb_offset_ms": (
                    prev.get("thumb_offset_ms")
                    if (prev and prev.get("thumb_offset_ms") is not None)
                    else (updated_post.get("thumb_offset_ms") if is_ig else None)
                ),
                "cover_media_id": (
                    prev.get("cover_media_id")
                    if (prev and prev.get("cover_media_id") is not None)
                    else (updated_post.get("cover_media_id") if is_ig else None)
                ),
                "media_alt_texts": dict(
                    (prev.get("media_alt_texts") or {})
                    if (prev and prev.get("media_alt_texts") is not None)
                    else ((updated_post.get("media_alt_texts") or {}) if is_ig else {})
                ),
                "link_url": prev.get("link_url") if prev else None,
                "board_id": prev.get("board_id") if prev else None,
                "board_section_id": prev.get("board_section_id") if prev else None,
                "category_id": prev.get("category_id") if prev else None,
                "default_language": prev.get("default_language") if prev else None,
                "recording_date": prev.get("recording_date") if prev else None,
                "playlist_id": prev.get("playlist_id") if prev else None,
                "made_for_kids": prev.get("made_for_kids") if prev else None,
                "embeddable": bool(prev.get("embeddable", True)) if prev else True,
                "public_stats_viewable": bool(prev.get("public_stats_viewable", True)) if prev else True,
                "license": prev.get("license") if prev else None,
                "visibility": prev.get("visibility") if prev else None,
                "disable_reshare": bool(prev.get("disable_reshare", False)) if prev else False,
                "reply_settings": prev.get("reply_settings") if prev else None,
                "recipient_phone": prev.get("recipient_phone") if prev else None,
                "template_name": prev.get("template_name") if prev else None,
                "template_language": prev.get("template_language") if prev else None,
                "template_components": list(prev.get("template_components") or []) if prev else [],
                "whatsapp_consent_confirmed": bool(prev.get("whatsapp_consent_confirmed", False)) if prev else False,
                "whatsapp_window_confirmed": bool(prev.get("whatsapp_window_confirmed", False)) if prev else False,
                "parse_mode": prev.get("parse_mode") if prev else None,
                "platform_settings": dict(prev.get("platform_settings") or {}) if prev else {},
                "media_ids": variant_media_oids,
                "enabled": True,
                "ai_generated": True,
            }
            is_valid, errs, warns = self.preview_service.validate_variant(
                variant=variant_data, account=account, media_items=v_media_items
            )
            variant_data["is_valid"] = is_valid
            variant_data["validation_errors"] = errs
            variant_data["validation_warnings"] = warns

            upserted = await self.variants.upsert_variant(
                user_id=user_id,
                post_id=updated_post["_id"],
                social_account_id=account["_id"],
                data=variant_data,
            )
            saved_variants.append(upserted)

        return _post_doc_to_out(updated_post, saved_variants)

    async def regenerate_variant(
        self, user_id: ObjectId, post_id: str, payload: RegenerateVariantRequest
    ) -> PostOut:
        doc = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Post not found.")
        if checked["status"] in (PostStatus.PUBLISHING, PostStatus.PUBLISHED):
            raise ConflictException(
                message=f"Cannot regenerate content while post status is '{checked['status']}'."
            )
        variants = await self.variants.list_for_post(user_id, checked["_id"])

        target_account_ids: list[str] = []
        if payload.social_account_id:
            target_account_ids = [payload.social_account_id]
        elif payload.platform:
            target_account_ids = [
                str(v["social_account_id"])
                for v in variants
                if v["platform"] == payload.platform.value
            ]
        else:
            raise ValidationException(
                message="Specify either social_account_id or platform to regenerate."
            )

        if not target_account_ids:
            raise ValidationException(message="No matching destination variant found on this post.")

        accounts = await self._validate_owned_accounts(user_id, target_account_ids)
        media_items = await self._validate_owned_media(
            user_id, [str(m) for m in checked.get("media_ids", [])]
        )

        post_fmt = payload.post_format or checked.get("post_format", "post")
        generated = await self.ai_service.generate_for_accounts(
            user_id=user_id,
            accounts=accounts,
            media_items=media_items,
            description=checked.get("description", ""),
            preferred_language=payload.preferred_language
            or checked.get("preferred_language", "en"),
            tone=payload.tone or checked.get("tone", "professional"),
            target_audience=checked.get("target_audience"),
            keywords=checked.get("keywords", []),
            call_to_action=checked.get("call_to_action"),
            extra_instructions=payload.instructions,
            post_format=post_fmt,
            platform_formats=(
                {str(accounts[0]["platform"]): payload.content_type}
                if payload.content_type and accounts
                else None
            ),
        )

        existing_by_acct = {str(v["social_account_id"]): v for v in variants}
        media_map = {str(m["_id"]): m for m in media_items}
        extra_v_mids = {
            str(mid)
            for aid in target_account_ids
            for mid in ((existing_by_acct.get(aid) or {}).get("media_ids") or [])
            if str(mid) not in media_map
        }
        if extra_v_mids:
            for d in await self.media_repo.find_many_owned(user_id, list(extra_v_mids)):
                media_map[str(d["_id"])] = d
        for account in accounts:
            acct_id_str = str(account["_id"])
            prev = existing_by_acct.get(acct_id_str)
            v_media_oids = (
                [m for m in prev.get("media_ids", []) if str(m) in media_map]
                if prev and prev.get("media_ids") is not None
                else [m["_id"] for m in media_items]
            )
            v_media_items = [media_map[str(mid)] for mid in v_media_oids if str(mid) in media_map]
            gen_fields = generated.get(acct_id_str, {})
            plat_val = account["platform"]
            is_ig = plat_val == SocialPlatform.INSTAGRAM.value
            resolved_ctype = (
                payload.content_type
                or (prev.get("content_type") if prev else None)
                or _default_content_type(plat_val, post_fmt if is_ig else None, v_media_items)
            )
            variant_data = {
                "platform": plat_val,
                "account_type": account["account_type"],
                "content_type": resolved_ctype,
                "caption": gen_fields.get("caption", ""),
                "title": gen_fields.get("title"),
                "hashtags": gen_fields.get("hashtags", []),
                "tags": gen_fields.get("tags", []),
                "alt_text": gen_fields.get("alt_text"),
                "call_to_action": None if is_ig else gen_fields.get("call_to_action", checked.get("call_to_action")),
                "privacy_status": (
                    (prev.get("privacy_status") if prev and prev.get("privacy_status") else None)
                    or gen_fields.get("privacy_status")
                    or _default_privacy_status(plat_val)
                ),
                "post_format": payload.post_format or (prev.get("post_format", post_fmt if is_ig else "post") if prev else (post_fmt if is_ig else "post")),
                "first_comment": prev.get("first_comment") if prev else (checked.get("first_comment") if is_ig else None),
                "location": prev.get("location") if prev else (checked.get("location") if is_ig else None),
                "location_id": prev.get("location_id") if prev else (checked.get("location_id") if is_ig else None),
                "share_to_feed": (
                    bool(prev.get("share_to_feed", checked.get("share_to_feed", True)))
                    if prev
                    else (bool(checked.get("share_to_feed", True)) if is_ig else True)
                ),
                "collaborators": list(
                    (prev.get("collaborators") or [])
                    if (prev and prev.get("collaborators") is not None)
                    else ((checked.get("collaborators") or []) if is_ig else [])
                ),
                "is_ai_generated": bool(
                    prev.get("is_ai_generated", checked.get("is_ai_generated", False))
                    if prev
                    else (checked.get("is_ai_generated", False) if is_ig else False)
                ),
                "disable_comments": bool(
                    prev.get("disable_comments", checked.get("disable_comments", False))
                    if prev
                    else (checked.get("disable_comments", False) if is_ig else False)
                ),
                "hide_like_and_view_counts": bool(
                    prev.get("hide_like_and_view_counts", checked.get("hide_like_and_view_counts", False))
                    if prev
                    else (checked.get("hide_like_and_view_counts", False) if is_ig else False)
                ),
                "thumb_offset_ms": (
                    prev.get("thumb_offset_ms")
                    if (prev and prev.get("thumb_offset_ms") is not None)
                    else (checked.get("thumb_offset_ms") if is_ig else None)
                ),
                "cover_media_id": (
                    prev.get("cover_media_id")
                    if (prev and prev.get("cover_media_id") is not None)
                    else (checked.get("cover_media_id") if is_ig else None)
                ),
                "media_alt_texts": dict(
                    (prev.get("media_alt_texts") or {})
                    if (prev and prev.get("media_alt_texts") is not None)
                    else ((checked.get("media_alt_texts") or {}) if is_ig else {})
                ),
                "link_url": prev.get("link_url") if prev else None,
                "board_id": prev.get("board_id") if prev else None,
                "board_section_id": prev.get("board_section_id") if prev else None,
                "category_id": prev.get("category_id") if prev else None,
                "default_language": prev.get("default_language") if prev else None,
                "recording_date": prev.get("recording_date") if prev else None,
                "playlist_id": prev.get("playlist_id") if prev else None,
                "made_for_kids": prev.get("made_for_kids") if prev else None,
                "embeddable": bool(prev.get("embeddable", True)) if prev else True,
                "public_stats_viewable": bool(prev.get("public_stats_viewable", True)) if prev else True,
                "license": prev.get("license") if prev else None,
                "visibility": prev.get("visibility") if prev else None,
                "disable_reshare": bool(prev.get("disable_reshare", False)) if prev else False,
                "reply_settings": prev.get("reply_settings") if prev else None,
                "recipient_phone": prev.get("recipient_phone") if prev else None,
                "template_name": prev.get("template_name") if prev else None,
                "template_language": prev.get("template_language") if prev else None,
                "template_components": list(prev.get("template_components") or []) if prev else [],
                "whatsapp_consent_confirmed": bool(prev.get("whatsapp_consent_confirmed", False)) if prev else False,
                "whatsapp_window_confirmed": bool(prev.get("whatsapp_window_confirmed", False)) if prev else False,
                "parse_mode": prev.get("parse_mode") if prev else None,
                "platform_settings": dict(prev.get("platform_settings") or {}) if prev else {},
                "media_ids": v_media_oids,
                "enabled": True,
                "ai_generated": True,
            }
            is_valid, errs, warns = self.preview_service.validate_variant(
                variant=variant_data, account=account, media_items=v_media_items
            )
            variant_data["is_valid"] = is_valid
            variant_data["validation_errors"] = errs
            variant_data["validation_warnings"] = warns
            await self.variants.upsert_variant(
                user_id=user_id,
                post_id=checked["_id"],
                social_account_id=account["_id"],
                data=variant_data,
            )

        updated_post = await self.posts.bump_version_and_invalidate_confirmation(
            post_id=checked["_id"], user_id=user_id
        )
        assert updated_post is not None
        all_variants = await self.variants.list_for_post(user_id, checked["_id"])
        return _post_doc_to_out(updated_post, all_variants)

    async def update_variant(
        self,
        user_id: ObjectId,
        post_id: str,
        variant_id: str,
        payload: UpdateVariantRequest,
    ) -> PostOut:
        doc = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Post not found.")
        if checked["status"] in (PostStatus.PUBLISHING, PostStatus.PUBLISHED):
            raise ConflictException(
                message=f"Cannot update variant while post status is '{checked['status']}'."
            )
        if payload.version is not None and int(checked.get("version", 1)) != payload.version:
            raise VersionConflictException()

        variant = await self.variants.find_owned_variant(variant_id, user_id, checked["_id"])
        checked_variant = assert_resource_owner(
            variant, user_id, not_found_message="Post variant not found."
        )

        account = await self.accounts.find_owned_by_id(
            checked_variant["social_account_id"], user_id
        )
        checked_account = assert_resource_owner(
            account, user_id, not_found_message="Connected account not found."
        )

        media_ids = (
            payload.media_ids
            if payload.media_ids is not None
            else [str(m) for m in checked_variant.get("media_ids", [])]
        )
        media_items = await self._validate_owned_media(user_id, media_ids)

        updates: dict[str, Any] = {}
        nullable_variant_fields = {
            "title",
            "alt_text",
            "call_to_action",
            "recipient_phone",
            "template_name",
            "template_language",
            "parse_mode",
            "first_comment",
            "location",
            "location_id",
            "thumb_offset_ms",
            "link_url",
            "board_id",
            "board_section_id",
            "category_id",
            "default_language",
            "recording_date",
            "playlist_id",
            "made_for_kids",
            "license",
            "visibility",
            "reply_settings",
        }
        for field in (
            "content_type",
            "caption",
            "title",
            "hashtags",
            "tags",
            "alt_text",
            "call_to_action",
            "privacy_status",
            "recipient_phone",
            "template_name",
            "template_language",
            "template_components",
            "whatsapp_consent_confirmed",
            "whatsapp_window_confirmed",
            "parse_mode",
            "post_format",
            "first_comment",
            "location",
            "location_id",
            "share_to_feed",
            "collaborators",
            "is_ai_generated",
            "disable_comments",
            "hide_like_and_view_counts",
            "thumb_offset_ms",
            "media_alt_texts",
            "link_url",
            "board_id",
            "board_section_id",
            "category_id",
            "default_language",
            "recording_date",
            "playlist_id",
            "made_for_kids",
            "embeddable",
            "public_stats_viewable",
            "license",
            "visibility",
            "disable_reshare",
            "reply_settings",
            "platform_settings",
            "enabled",
        ):
            val = getattr(payload, field)
            if field in payload.model_fields_set and (val is not None or field in nullable_variant_fields):
                updates[field] = val
        if "cover_media_id" in payload.model_fields_set:
            if payload.cover_media_id:
                cover_docs = await self._validate_owned_media(user_id, [payload.cover_media_id])
                updates["cover_media_id"] = cover_docs[0]["_id"] if cover_docs else None
            else:
                updates["cover_media_id"] = None
        if payload.media_ids is not None:
            updates["media_ids"] = [m["_id"] for m in media_items]

        merged_variant = {**checked_variant, **updates}
        is_valid, errs, warns = self.preview_service.validate_variant(
            variant=merged_variant, account=checked_account, media_items=media_items
        )
        updates["is_valid"] = is_valid
        updates["validation_errors"] = errs
        updates["validation_warnings"] = warns

        await self.variants.update_owned_by_id(checked_variant["_id"], user_id, updates)
        updated_post = await self.posts.bump_version_and_invalidate_confirmation(
            post_id=checked["_id"], user_id=user_id
        )
        assert updated_post is not None
        all_variants = await self.variants.list_for_post(user_id, checked["_id"])
        return _post_doc_to_out(updated_post, all_variants)

    async def validate_post(self, user_id: ObjectId, post_id: str) -> dict[str, Any]:
        doc = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Post not found.")
        variants = await self.variants.list_for_post(user_id, checked["_id"])
        if not variants:
            raise ValidationException(message="Post has no destination account variants.")

        all_accounts = await self.accounts.find_many_owned(
            user_id, [v["social_account_id"] for v in variants]
        )
        acct_map = {str(a["_id"]): a for a in all_accounts}

        # Batch fetch all referenced media items
        all_media_ids = list({str(mid) for v in variants for mid in v.get("media_ids", [])})
        media_docs = (
            await self.media_repo.find_many_owned(user_id, all_media_ids) if all_media_ids else []
        )
        media_map = {str(m["_id"]): m for m in media_docs}

        results = []
        eligible_count = 0
        for v in variants:
            if not v.get("enabled", True):
                continue
            acct = acct_map.get(str(v["social_account_id"]))
            if acct is None:
                is_valid = False
                errs = ["Connected social account no longer exists."]
                warns: list[str] = []
            else:
                v_media = [
                    media_map[str(mid)] for mid in v.get("media_ids", []) if str(mid) in media_map
                ]
                is_valid, errs, warns = self.preview_service.validate_variant(
                    variant=v, account=acct, media_items=v_media
                )
            await self.variants.update_owned_by_id(
                v["_id"],
                user_id,
                {
                    "is_valid": is_valid,
                    "validation_errors": errs,
                    "validation_warnings": warns,
                },
            )
            if is_valid:
                eligible_count += 1
            results.append(
                {
                    "variant_id": str(v["_id"]),
                    "social_account_id": str(v["social_account_id"]),
                    "platform": v["platform"],
                    "is_valid": is_valid,
                    "errors": errs,
                    "warnings": warns,
                }
            )

        return {
            "post_id": str(checked["_id"]),
            "version": int(checked.get("version", 1)),
            "all_valid": eligible_count > 0 and all(r["is_valid"] for r in results),
            "eligible_destinations": eligible_count,
            "variants": results,
        }

    async def get_previews(self, user_id: ObjectId, post_id: str) -> list[PlatformPreviewOut]:
        doc = await self.posts.find_owned_by_id(post_id, user_id)
        checked = assert_resource_owner(doc, user_id, not_found_message="Post not found.")
        variants = await self.variants.list_for_post(user_id, checked["_id"])

        all_accounts = (
            await self.accounts.find_many_owned(user_id, [v["social_account_id"] for v in variants])
            if variants
            else []
        )
        acct_map = {str(a["_id"]): a for a in all_accounts}

        all_media_ids = list(
            {str(mid) for v in variants for mid in v.get("media_ids", [])}
            | {str(v["cover_media_id"]) for v in variants if v.get("cover_media_id")}
        )
        media_docs = (
            await self.media_repo.find_many_owned(user_id, all_media_ids) if all_media_ids else []
        )
        media_map = {str(m["_id"]): m for m in media_docs}

        previews: list[PlatformPreviewOut] = []
        for v in variants:
            acct = acct_map.get(str(v["social_account_id"]))
            if acct is None:
                continue
            v_media = [
                media_map[str(mid)] for mid in v.get("media_ids", []) if str(mid) in media_map
            ]
            cover_doc = media_map.get(str(v["cover_media_id"])) if v.get("cover_media_id") else None
            previews.append(
                await self.preview_service.build_preview(
                    variant=v, account=acct, media_items=v_media, cover_media=cover_doc
                )
            )
        return previews
