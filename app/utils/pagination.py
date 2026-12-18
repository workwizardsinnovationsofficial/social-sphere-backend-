import math
from typing import Any

from pydantic import BaseModel, Field


class PageMeta(BaseModel):
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)
    total: int = Field(ge=0)
    total_pages: int = Field(ge=0)
    has_next: bool
    has_prev: bool


class CursorPageMeta(BaseModel):
    limit: int = Field(ge=1, le=100)
    next_cursor: str | None = None
    has_more: bool = False


class PaginatedResult(BaseModel):
    items: list[Any]
    pagination: PageMeta


def build_page_meta(*, page: int, page_size: int, total: int) -> PageMeta:
    """Build consistent offset pagination metadata."""
    total_pages = math.ceil(total / page_size) if total > 0 else 0
    return PageMeta(
        page=page,
        page_size=page_size,
        total=total,
        total_pages=total_pages,
        has_next=page < total_pages,
        has_prev=page > 1 and total_pages > 0,
    )
