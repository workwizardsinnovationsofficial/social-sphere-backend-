from datetime import datetime
from typing import Any, Generic, TypeVar

from fastapi import Request
from pydantic import (
    BaseModel,
    ConfigDict,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    model_serializer,
)

from app.utils.pagination import PageMeta
from app.utils.time import (
    DEFAULT_TIMEZONE,
    ensure_utc,
    format_display_payload,
    resolve_zone,
    to_user_timezone,
)

T = TypeVar("T")
_UTC_PRESERVED_FIELDS = frozenset({"scheduled_at_utc"})


class ISTResponseModel(BaseModel):
    """Base output model converting UTC timestamps once to Asia/Kolkata display fields."""

    display_timezone: str = DEFAULT_TIMEZONE

    @model_serializer(mode="wrap")
    def _serialize_with_ist_display(
        self,
        handler: SerializerFunctionWrapHandler,
        info: SerializationInfo,
    ) -> dict[str, Any]:
        dumped: dict[str, Any] = handler(self)
        tz_name, _ = resolve_zone(self.display_timezone)
        display_times: dict[str, dict[str, str]] = {}
        is_json = info.mode == "json"

        for field_name in type(self).model_fields:
            if field_name in ("display_timezone", "display_times"):
                continue
            raw_val = getattr(self, field_name, None)
            if isinstance(raw_val, datetime):
                utc_dt = ensure_utc(raw_val)
                assert utc_dt is not None
                display_times[field_name] = format_display_payload(utc_dt, tz_name)
                if field_name in _UTC_PRESERVED_FIELDS:
                    dumped[field_name] = utc_dt.isoformat() if is_json else utc_dt
                else:
                    local_dt = to_user_timezone(utc_dt, tz_name)
                    dumped[field_name] = local_dt.isoformat() if is_json else local_dt

        dumped["display_timezone"] = tz_name
        dumped["display_times"] = display_times
        return dumped


class StrictRequestSchema(BaseModel):
    """Base schema for request payloads that forbids unexpected fields (anti-mass-assignment)."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ErrorDetail(BaseModel):
    model_config = ConfigDict(extra="allow")

    code: str
    message: str
    details: Any = None


class ErrorResponse(BaseModel):
    success: bool = False
    error: ErrorDetail
    request_id: str | None = None


class ApiResponse(BaseModel, Generic[T]):
    success: bool = True
    message: str = "Operation completed successfully"
    data: T | None = None
    request_id: str | None = None


class PaginatedData(BaseModel, Generic[T]):
    items: list[T]
    pagination: PageMeta


def get_request_id(request: Request | None) -> str | None:
    if request is None:
        return None
    return getattr(request.state, "request_id", None)


def ok_response(
    data: Any = None,
    *,
    message: str = "Operation completed successfully",
    request: Request | None = None,
) -> dict[str, Any]:
    return {
        "success": True,
        "message": message,
        "data": data,
        "request_id": get_request_id(request),
    }
