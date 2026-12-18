import io
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import patch

import pytest
from app.core.database import Collections, get_db_manager
from app.enums.media import MediaStatus, MediaType
from app.services.ai_service import (
    _downscale_image_if_needed,
    _extract_streaming_platform_updates,
)
from app.utils.time import utc_now
from bson import ObjectId
from httpx import AsyncClient
from PIL import Image


def test_incremental_streaming_json_parser() -> None:
    allowed = {"instagram", "x"}

    # Partial first platform still mid-caption with escaped quote & newline
    partial_1 = '{"instagram": {"caption": "Hello \\"Creators\\"\\nLine 2'
    completed_1, live_1 = _extract_streaming_platform_updates(partial_1, allowed)
    assert completed_1 == {}
    assert live_1 == {"instagram": {"caption": 'Hello "Creators"\nLine 2'}}

    # First platform completed, second platform streaming
    partial_2 = (
        '{"instagram": {"caption": "Ready IG", "hashtags": ["Launch"], "alt_text": "Photo"}, '
        '"x": {"text": "Fast X upd'
    )
    completed_2, live_2 = _extract_streaming_platform_updates(partial_2, allowed)
    assert "instagram" in completed_2
    assert completed_2["instagram"]["caption"] == "Ready IG"
    assert live_2 == {"x": {"caption": "Fast X upd"}}


def test_large_image_downscaled_for_fast_ai_upload() -> None:
    # Build a noisy high-res image > 350 KB so resizing runs
    img = Image.effect_noise((1800, 1800), 64.0).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    raw = buf.getvalue()
    assert len(raw) > 350 * 1024

    resized, mime = _downscale_image_if_needed(raw, "image/png")
    assert mime == "image/jpeg"
    assert len(resized) < len(raw)
    with Image.open(io.BytesIO(resized)) as out_img:
        assert max(out_img.size) <= 1024


class _FakeGeminiStreamResponse:
    def __init__(self, lines: list[str], status_code: int = 200) -> None:
        self._lines = lines
        self.status_code = status_code

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in self._lines:
            yield line

    async def aread(self) -> bytes:
        return b""


@pytest.mark.asyncio
async def test_ai_stream_endpoint_emits_deltas_and_complete(
    client: AsyncClient, verified_user_factory: Any
) -> None:
    user = await verified_user_factory(email="ai_stream@example.com")
    headers = user["headers"]
    uid = user["user"]["id"]

    db = get_db_manager().get_async_db()
    now = utc_now()
    media_res = await db[Collections.MEDIA].insert_one(
        {
            "user_id": ObjectId(uid),
            "filename": "banner.jpg",
            "object_key": "uploads/test/banner.jpg",
            "media_type": MediaType.IMAGE.value,
            "mime_type": "image/jpeg",
            "file_size_bytes": 512,
            "status": MediaStatus.READY.value,
            "width": 1080,
            "height": 1080,
            "created_at": now,
            "updated_at": now,
        }
    )
    img_id = str(media_res.inserted_id)

    sse_lines = [
        "event: interaction.created",
        'data: {"event_type":"interaction.created","interaction":{"id":"i1","status":"in_progress"}}',
        "",
        "event: step.delta",
        'data: {"event_type":"step.delta","index":0,"delta":{"type":"text","text":"{\\"instagram\\": {\\"caption\\": \\"Speedy "}}',
        "",
        "event: step.delta",
        'data: {"event_type":"step.delta","index":0,"delta":{"type":"text","text":"AI copy!\\", \\"hashtags\\": [\\"Fast\\"]}"}}',
        "",
        "event: step.delta",
        'data: {"event_type":"step.delta","index":0,"delta":{"type":"text","text":", \\"x\\": {\\"text\\": \\"Quick X post\\"}}"}}',
        "",
        "event: interaction.completed",
        'data: {"event_type":"interaction.completed","interaction":{"id":"i1","status":"completed","usage":{"total_input_tokens":50,"total_output_tokens":40,"total_tokens":90}}}',
        "",
    ]

    class _FakeHttpClient:
        is_closed = False

        @asynccontextmanager
        async def stream(self, method: str, url: str, **kwargs: Any) -> AsyncIterator[_FakeGeminiStreamResponse]:
            assert method == "POST"
            assert url.endswith("/interactions")
            assert kwargs["json"]["stream"] is True
            yield _FakeGeminiStreamResponse(sse_lines)

    async def _fake_r2_bytes(self: Any, object_key: str, *, byte_range: str | None = None) -> bytes:
        return b"\xff\xd8\xff\xe0MOCK_IMG"

    with (
        patch("app.services.ai_service.AIService._get_gemini_http_client", return_value=_FakeHttpClient()),
        patch("app.services.storage_service.R2StorageService.get_object_bytes", new=_fake_r2_bytes),
    ):
        resp = await client.post(
            "/api/v1/ai/generate-descriptions/stream",
            headers=headers,
            json={
                "platforms": ["instagram", "x"],
                "media_ids": [img_id],
                "description": "Fast AI test",
                "preferred_language": "en",
            },
        )

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")

    events: list[tuple[str, dict[str, Any]]] = []
    for raw_frame in resp.text.strip().split("\n\n"):
        ev_name = ""
        ev_data = ""
        for line in raw_frame.splitlines():
            if line.startswith("event:"):
                ev_name = line[6:].strip()
            elif line.startswith("data:"):
                ev_data = line[5:].strip()
        if ev_name and ev_data:
            events.append((ev_name, json.loads(ev_data)))

    names = [name for name, _ in events]
    assert "status" in names
    assert "platform.delta" in names
    assert names.count("platform.complete") == 2
    assert names[-1] == "complete"

    complete_payload = events[-1][1]
    assert complete_payload["model"] == "gemini-4-hydrogen"
    assert complete_payload["descriptions_by_platform"]["instagram"]["caption"] == "Speedy AI copy!"
    assert complete_payload["descriptions_by_platform"]["instagram"]["hashtags"] == ["Fast"]
    assert complete_payload["descriptions_by_platform"]["x"]["caption"] == "Quick X post"
