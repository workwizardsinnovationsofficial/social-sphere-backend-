from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from app.utils.time import (
    DEFAULT_TIMEZONE,
    convert_to_utc,
    ensure_utc,
    format_date_display,
    format_datetime_display,
    format_display_payload,
    format_time_display,
    parse_date_filter_to_utc_range,
    parse_indian_or_iso_datetime,
    to_ist,
    to_user_timezone,
    utc_now,
)


def test_ist_default_and_utc_to_ist_midnight_boundary() -> None:
    assert DEFAULT_TIMEZONE == "Asia/Kolkata"
    assert utc_now().tzinfo == UTC

    # 11/12/2026 07:30 PM UTC == 12/12/2026 01:00 AM IST (crosses midnight in India)
    utc_dt = datetime(2026, 12, 11, 19, 30, 0, tzinfo=UTC)
    ist_dt = to_ist(utc_dt)

    assert ist_dt.utcoffset() == timedelta(hours=5, minutes=30)
    assert format_date_display(utc_dt) == "12/12/2026"
    assert format_time_display(utc_dt) == "01:00 AM IST"
    assert format_datetime_display(utc_dt) == "12/12/2026, 01:00 AM IST"

    payload = format_display_payload(utc_dt)
    assert payload["date"] == "12/12/2026"
    assert payload["time"] == "01:00 AM IST"
    assert payload["datetime"] == "12/12/2026, 01:00 AM IST"
    assert payload["timezone"] == "Asia/Kolkata"
    assert payload["iso"].endswith("+05:30")


def test_no_double_timezone_conversion() -> None:
    utc_dt = datetime(2026, 5, 1, 18, 26, 0, tzinfo=UTC)
    first_ist = to_ist(utc_dt)
    second_ist = to_ist(first_ist)
    third_ist = to_user_timezone(second_ist, "Asia/Kolkata")

    assert first_ist == second_ist == third_ist
    assert ensure_utc(first_ist) == utc_dt
    assert format_datetime_display(first_ist) == "01/05/2026, 11:56 PM IST"


def test_parse_indian_and_iso_scheduling_inputs() -> None:
    # 1. Naive ISO string defaults to IST when timezone is Asia/Kolkata
    naive_iso = parse_indian_or_iso_datetime("2026-12-12T23:30:00")
    assert convert_to_utc(naive_iso, DEFAULT_TIMEZONE) == datetime(2026, 12, 12, 18, 0, 0, tzinfo=UTC)

    # 2. Indian DD/MM/YYYY 12-hour AM/PM string converts accurately to UTC
    indian_str = parse_indian_or_iso_datetime("12/12/2026, 11:30 PM")
    assert convert_to_utc(indian_str, DEFAULT_TIMEZONE) == datetime(2026, 12, 12, 18, 0, 0, tzinfo=UTC)

    # 3. Explicit IST suffix preserves Asia/Kolkata even if another zone fallback were supplied
    ist_suffixed = parse_indian_or_iso_datetime("12/12/2026, 11:30 PM IST")
    assert convert_to_utc(ist_suffixed, "UTC") == datetime(2026, 12, 12, 18, 0, 0, tzinfo=UTC)

    # 4. Offset-aware ISO string does not double-convert
    offset_aware = parse_indian_or_iso_datetime("2026-12-12T23:30:00+05:30")
    assert convert_to_utc(offset_aware, DEFAULT_TIMEZONE) == datetime(
        2026, 12, 12, 18, 0, 0, tzinfo=UTC
    )

    # 5. Another timezone (e.g. America/New_York EST -05:00) converts cleanly from its instant to IST
    ny_dt = datetime(2026, 1, 15, 9, 0, 0, tzinfo=ZoneInfo("America/New_York"))
    assert format_datetime_display(ny_dt) == "15/01/2026, 07:30 PM IST"


def test_calendar_day_boundaries_in_ist() -> None:
    start_utc = parse_date_filter_to_utc_range("12/12/2026", tz_name=DEFAULT_TIMEZONE, end_of_day=False)
    end_utc = parse_date_filter_to_utc_range("12/12/2026", tz_name=DEFAULT_TIMEZONE, end_of_day=True)

    # 12/12/2026 00:00:00 IST == 11/12/2026 18:30:00 UTC
    assert start_utc == datetime(2026, 12, 11, 18, 30, 0, tzinfo=UTC)
    # 12/12/2026 23:59:59.999999 IST == 12/12/2026 18:29:59.999999 UTC
    assert end_utc == datetime(2026, 12, 12, 18, 29, 59, 999999, tzinfo=UTC)
