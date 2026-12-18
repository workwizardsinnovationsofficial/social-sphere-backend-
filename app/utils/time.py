from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "Asia/Kolkata"
IST_ZONE = ZoneInfo(DEFAULT_TIMEZONE)

_INDIAN_DATETIME_FORMATS: tuple[str, ...] = (
    "%d/%m/%Y, %I:%M %p",
    "%d/%m/%Y %I:%M %p",
    "%d/%m/%Y, %I:%M:%S %p",
    "%d/%m/%Y %I:%M:%S %p",
    "%d/%m/%Y %H:%M",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y",
    "%d-%m-%Y, %I:%M %p",
    "%d-%m-%Y %I:%M %p",
)


def utc_now() -> datetime:
    """Return current timezone-aware UTC datetime (independent of host OS timezone)."""
    return datetime.now(UTC)


def ensure_utc(dt: datetime | None) -> datetime | None:
    """Normalize a datetime to timezone-aware UTC without double conversion."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def resolve_zone(tz_name: str | None = None) -> tuple[str, ZoneInfo]:
    """Resolve an IANA timezone name, defaulting to Asia/Kolkata (IST)."""
    candidate = (tz_name or "").strip() or DEFAULT_TIMEZONE
    try:
        return candidate, ZoneInfo(candidate)
    except ZoneInfoNotFoundError:
        return DEFAULT_TIMEZONE, IST_ZONE


def to_user_timezone(dt: datetime, tz_name: str = DEFAULT_TIMEZONE) -> datetime:
    """Convert a UTC or aware datetime once to the target IANA timezone (default Asia/Kolkata)."""
    aware_utc = ensure_utc(dt)
    assert aware_utc is not None
    _, tz = resolve_zone(tz_name)
    return aware_utc.astimezone(tz)


def to_ist(dt: datetime) -> datetime:
    """Convert a UTC or aware datetime once to Indian Standard Time (Asia/Kolkata)."""
    return to_user_timezone(dt, DEFAULT_TIMEZONE)


def convert_to_utc(dt: datetime, tz_name: str = DEFAULT_TIMEZONE) -> datetime:
    """Convert an input schedule datetime to timezone-aware UTC without double conversion."""
    cleaned = (tz_name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    tz = ZoneInfo(cleaned)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz).astimezone(UTC)
    return dt.astimezone(UTC)


def parse_indian_or_iso_datetime(value: Any) -> Any:
    """Parse ISO-8601 or Indian DD/MM/YYYY (12-hour AM/PM / 24h) datetime strings cleanly."""
    if not isinstance(value, str):
        return value
    raw = value.strip()
    if not raw:
        return value

    has_ist_suffix = False
    upper = raw.upper()
    if upper.endswith(" IST"):
        has_ist_suffix = True
        raw = raw[:-4].strip().rstrip(",").strip()

    try:
        parsed = datetime.fromisoformat(raw)
        if has_ist_suffix and parsed.tzinfo is None:
            return parsed.replace(tzinfo=IST_ZONE)
        return parsed
    except ValueError:
        pass

    for fmt in _INDIAN_DATETIME_FORMATS:
        try:
            parsed = datetime.strptime(raw, fmt)
            if has_ist_suffix:
                return parsed.replace(tzinfo=IST_ZONE)
            return parsed
        except ValueError:
            continue
    return value


def parse_date_filter_to_utc_range(
    date_str: str, *, tz_name: str = DEFAULT_TIMEZONE, end_of_day: bool = False
) -> datetime:
    """Parse DD/MM/YYYY or YYYY-MM-DD calendar date filter into start/end UTC instant."""
    raw = date_str.strip()
    parsed: datetime | None = None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(raw, fmt)
            break
        except ValueError:
            continue
    if parsed is None:
        dt = parse_indian_or_iso_datetime(raw)
        if isinstance(dt, datetime):
            return convert_to_utc(dt, tz_name)
        raise ValueError(f"Invalid calendar date '{date_str}'. Use DD/MM/YYYY or YYYY-MM-DD.")

    if end_of_day:
        parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999999)
    else:
        parsed = parsed.replace(hour=0, minute=0, second=0, microsecond=0)
    return convert_to_utc(parsed, tz_name)


def _tz_abbreviation(local_dt: datetime, canonical_tz: str) -> str:
    if canonical_tz == DEFAULT_TIMEZONE:
        return "IST"
    return local_dt.tzname() or canonical_tz


def format_date_display(dt: datetime, tz_name: str = DEFAULT_TIMEZONE) -> str:
    """Format a datetime as DD/MM/YYYY in the target timezone (default IST)."""
    local_dt = to_user_timezone(dt, tz_name)
    return local_dt.strftime("%d/%m/%Y")


def format_time_display(dt: datetime, tz_name: str = DEFAULT_TIMEZONE) -> str:
    """Format a datetime as 12-hour hh:mm AM/PM IST."""
    canonical_tz, _ = resolve_zone(tz_name)
    local_dt = to_user_timezone(dt, canonical_tz)
    return f"{local_dt.strftime('%I:%M %p')} {_tz_abbreviation(local_dt, canonical_tz)}"


def format_datetime_display(dt: datetime, tz_name: str = DEFAULT_TIMEZONE) -> str:
    """Format a datetime as DD/MM/YYYY, hh:mm AM/PM IST."""
    canonical_tz, _ = resolve_zone(tz_name)
    local_dt = to_user_timezone(dt, canonical_tz)
    return f"{local_dt.strftime('%d/%m/%Y, %I:%M %p')} {_tz_abbreviation(local_dt, canonical_tz)}"


def format_display_payload(dt: datetime, tz_name: str = DEFAULT_TIMEZONE) -> dict[str, str]:
    """Return complete user-facing formatted date, 12-hour time, datetime, and ISO offset."""
    canonical_tz, _ = resolve_zone(tz_name)
    local_dt = to_user_timezone(dt, canonical_tz)
    abbr = _tz_abbreviation(local_dt, canonical_tz)
    return {
        "date": local_dt.strftime("%d/%m/%Y"),
        "time": f"{local_dt.strftime('%I:%M %p')} {abbr}",
        "datetime": f"{local_dt.strftime('%d/%m/%Y, %I:%M %p')} {abbr}",
        "iso": local_dt.isoformat(),
        "timezone": canonical_tz,
    }


def utc_after(*, minutes: int = 0, days: int = 0, seconds: int = 0) -> datetime:
    """Return a timezone-aware UTC datetime offset into the future."""
    return utc_now() + timedelta(days=days, minutes=minutes, seconds=seconds)
