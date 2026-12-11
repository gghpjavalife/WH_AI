"""Shared HTTP response helpers that do not depend on a transport library."""

from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime


def retry_after_seconds(
    value: str | None,
    fallback: float | None = None,
    *,
    now: datetime | None = None,
) -> float | None:
    """Parse a Retry-After delta or HTTP date, returning a non-negative delay."""
    if not value:
        return fallback
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return fallback

    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    else:
        current_time = current_time.astimezone(timezone.utc)
    return max(0.0, (retry_at - current_time).total_seconds())
