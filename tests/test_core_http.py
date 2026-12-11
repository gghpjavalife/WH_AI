from datetime import datetime, timezone

from core.http import retry_after_seconds


def test_retry_after_accepts_delta_seconds():
    assert retry_after_seconds("2.5") == 2.5


def test_retry_after_parses_http_date_against_supplied_time():
    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)

    assert retry_after_seconds(
        "Fri, 11 Dec 2026 12:00:05 GMT",
        now=now,
    ) == 5


def test_retry_after_clamps_past_dates_and_uses_fallback_for_invalid_input():
    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)

    assert retry_after_seconds("Fri, 11 Dec 2026 11:59:55 GMT", now=now) == 0
    assert retry_after_seconds("invalid", fallback=3) == 3
    assert retry_after_seconds(None) is None
