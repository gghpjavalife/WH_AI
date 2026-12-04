"""Incremental, rate-limited daily OHLCV history synchronization for Stage 2."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import logging
import math
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
from urllib.parse import quote
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pandas as pd

from core.config import settings
from services.cloud import turso_is_configured
from services.stage_cache import (
    acquire_pipeline_lease,
    read_daily_equity_histories,
    read_daily_equity_history_states,
    read_daily_equity_history,
    release_pipeline_lease,
    renew_pipeline_lease,
    upsert_daily_equity_history,
)
from services.stage0_bootstrap import (
    LEGACY_STAGE0_DB_PATH,
    STAGE0_DB_PATH,
    canonical_equity_instrument_key,
)

IST = ZoneInfo("Asia/Kolkata")
HISTORY_DAYS = 380
MINIMUM_HISTORY_BARS = 260
MAX_CONCURRENT_REQUESTS = 5
REQUEST_STAGGER_SECONDS = 0.09
MAX_RETRIES = 5
LEASE_SECONDS = 300
LEASE_POLL_SECONDS = 1.0
RETRY_BASE_SECONDS = 0.5
_memory_history: dict[str, dict[str, Any]] = {}
_memory_history_lock = threading.RLock()
_memory_sync_lease: tuple[str, float] | None = None
logger = logging.getLogger(__name__)


class HistorySyncError(RuntimeError):
    """Raised when one or more symbols fail while other checkpoints are retained."""

    def __init__(self, failures: Mapping[str, str], completed: int):
        self.failures = dict(failures)
        self.completed = completed
        summary = "; ".join(
            f"{instrument_key}: {error}"
            for instrument_key, error in list(self.failures.items())[:5]
        )
        super().__init__(
            f"Daily history sync completed {completed} symbol(s), but "
            f"{len(failures)} failed. {summary}"
        )


class UnsupportedInstrumentError(RuntimeError):
    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(
            f"Upstox historical candle request returned HTTP {status_code} "
            "for an unsupported instrument."
        )


def _canonical_instrument_key(instrument_key: str) -> str:
    if not isinstance(instrument_key, str) or not instrument_key.strip():
        raise ValueError("A non-empty Upstox instrument key is required.")
    key = instrument_key.strip().upper().replace(":", "|")
    parts = key.split("|", 1)
    if len(parts) != 2 or parts[0] not in {"NSE_EQ", "BSE_EQ"} or not parts[1]:
        raise ValueError(f"Invalid NSE/BSE equity instrument key: {instrument_key!r}.")
    return key


def latest_completed_ist_trading_date(now: datetime | None = None) -> date:
    """Return the latest completed weekday candle boundary in Indian market time."""
    local_now = now or datetime.now(IST)
    if local_now.tzinfo is None:
        local_now = local_now.replace(tzinfo=IST)
    else:
        local_now = local_now.astimezone(IST)
    result = local_now.date()
    if local_now.time().replace(tzinfo=None) < datetime_time(15, 30):
        result -= timedelta(days=1)
    while result.weekday() >= 5:
        result -= timedelta(days=1)
    return result


def _parse_trading_date(timestamp: Any) -> str:
    if isinstance(timestamp, datetime):
        parsed = timestamp
    elif isinstance(timestamp, date):
        parsed = datetime.combine(timestamp, datetime_time.min, tzinfo=IST)
    elif isinstance(timestamp, str) and timestamp.strip():
        text = timestamp.strip()
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as error:
            raise ValueError(f"Invalid Upstox candle timestamp: {timestamp!r}.") from error
    else:
        raise ValueError("Upstox candle is missing a valid timestamp.")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    else:
        parsed = parsed.astimezone(IST)
    return parsed.date().isoformat()


def normalize_upstox_candles(candles: Any) -> list[dict[str, Any]]:
    """Normalize newest-first Upstox rows to ascending, validated daily OHLCV."""
    if not isinstance(candles, list):
        raise ValueError("Upstox historical response must contain a candle list.")
    normalized: dict[str, dict[str, Any]] = {}
    for row in candles:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        trade_date = _parse_trading_date(row[0])
        values: list[float] = []
        valid = True
        for value in row[1:6]:
            if isinstance(value, bool):
                valid = False
                break
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                valid = False
                break
            if not math.isfinite(number):
                valid = False
                break
            values.append(number)
        if not valid:
            continue
        open_price, high_price, low_price, close_price, volume_value = values
        if (
            min(open_price, high_price, low_price, close_price) <= 0
            or low_price > min(open_price, close_price)
            or high_price < max(open_price, close_price)
            or volume_value < 0
        ):
            continue
        volume = int(volume_value)
        if volume != volume_value:
            continue
        normalized[trade_date] = {
            "trade_date": trade_date,
            "open": open_price,
            "high": high_price,
            "low": low_price,
            "close": close_price,
            "volume": volume,
        }
    return [normalized[trade_date] for trade_date in sorted(normalized)]


def init_history_sync(db_path: str | Path = STAGE0_DB_PATH) -> None:
    """Keep the compatibility initializer; tables are created on first write."""


def _read_legacy_local_histories(
    instrument_keys: Sequence[str],
) -> dict[str, dict[str, Any]]:
    keys = list(dict.fromkeys(instrument_keys))
    if not keys or not LEGACY_STAGE0_DB_PATH.is_file():
        return {}
    connection = sqlite3.connect(
        f"file:{LEGACY_STAGE0_DB_PATH.as_posix()}?mode=ro",
        uri=True,
    )
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if "daily_ohlcv_history" not in tables:
            return {}
        placeholders = ",".join("?" for _ in keys)
        bars = connection.execute(
            "SELECT instrument_key, trade_date, open, high, low, close, volume "
            "FROM daily_ohlcv_history "
            f"WHERE instrument_key IN ({placeholders}) ORDER BY trade_date",
            keys,
        ).fetchall()
        metadata = {}
        if "history_sync_meta" in tables:
            metadata = {
                row[0]: {"last_synced_date": row[1], "updated_at": row[3]}
                for row in connection.execute(
                    "SELECT instrument_key, last_synced_date, bar_count, updated_at "
                    f"FROM history_sync_meta WHERE instrument_key IN ({placeholders})",
                    keys,
                )
            }
    except sqlite3.Error:
        logger.exception(
            "Could not read legacy local daily history cache at %s.",
            LEGACY_STAGE0_DB_PATH,
        )
        return {}
    finally:
        connection.close()

    records: dict[str, dict[str, Any]] = {}
    for instrument_key, trade_date, open_price, high, low, close, volume in bars:
        record = records.setdefault(
            instrument_key,
            {"candles": [], "last_synced_date": None, "updated_at": None},
        )
        record["candles"].append(
            {
                "trade_date": trade_date,
                "open": open_price,
                "high": high,
                "low": low,
                "close": close,
                "volume": volume,
            }
        )
    for key, record in records.items():
        record.update(metadata.get(key, {}))
        record["last_synced_date"] = record.get("last_synced_date") or (
            record["candles"][-1]["trade_date"]
        )
        record["bar_count"] = len(record["candles"])
    return records


def _read_history(instrument_key: str) -> dict[str, Any] | None:
    if turso_is_configured():
        cached = read_daily_equity_history(instrument_key)
    else:
        with _memory_history_lock:
            cached = _memory_history.get(instrument_key)
    if cached is not None:
        return cached
    return _read_legacy_local_histories([instrument_key]).get(instrument_key)


def _write_history(instrument_key: str, payload: dict[str, Any]) -> None:
    if turso_is_configured():
        upsert_daily_equity_history(instrument_key, payload)
        return
    with _memory_history_lock:
        _memory_history[instrument_key] = payload


def _read_symbol_state(
    db_path: str | Path, instrument_key: str
) -> tuple[str | None, int]:
    return _history_state(_read_history(instrument_key))


def _history_state(record: dict[str, Any] | None) -> tuple[str | None, int]:
    record = record or {}
    candles = record.get("candles")
    candles = candles if isinstance(candles, list) else []
    checkpoint = record.get("last_synced_date") or (
        candles[-1].get("trade_date") if candles else None
    )
    try:
        count = int(record.get("bar_count", len(candles)) or 0)
    except (TypeError, ValueError, OverflowError):
        count = len(candles)
    return str(checkpoint) if checkpoint else None, count


def _acquire_lease(db_path: str | Path) -> str | None:
    global _memory_sync_lease
    owner = uuid4().hex
    now = time.time()
    if turso_is_configured():
        acquired = acquire_pipeline_lease(
            "lease:daily_history", owner, now, now + LEASE_SECONDS
        )
        if acquired is not None:
            return owner if acquired else None
    with _memory_history_lock:
        if _memory_sync_lease and _memory_sync_lease[1] > now:
            return None
        _memory_sync_lease = (owner, now + LEASE_SECONDS)
        return owner


def _renew_lease(db_path: str | Path, owner: str) -> None:
    global _memory_sync_lease
    now = time.time()
    if turso_is_configured():
        renew_pipeline_lease("lease:daily_history", owner, now + LEASE_SECONDS)
    with _memory_history_lock:
        if _memory_sync_lease and _memory_sync_lease[0] == owner:
            _memory_sync_lease = (owner, now + LEASE_SECONDS)


def _release_lease(db_path: str | Path, owner: str) -> None:
    global _memory_sync_lease
    if turso_is_configured():
        release_pipeline_lease("lease:daily_history", owner)
    with _memory_history_lock:
        if _memory_sync_lease and _memory_sync_lease[0] == owner:
            _memory_sync_lease = None


def _store_symbol_history(
    db_path: str | Path,
    instrument_key: str,
    candles: Sequence[Mapping[str, Any]],
    last_synced_date: date,
    *,
    existing_record: Mapping[str, Any] | None = None,
) -> int:
    record = (
        dict(existing_record)
        if existing_record is not None
        else _read_history(instrument_key) or {}
    )
    merged = {
        candle["trade_date"]: candle
        for candle in record.get("candles", [])
        if isinstance(candle, dict) and isinstance(candle.get("trade_date"), str)
    }
    for candle in candles:
        merged[str(candle["trade_date"])] = dict(candle)
    ordered = [merged[key] for key in sorted(merged)]
    _write_history(
        instrument_key,
        {
            "candles": ordered,
            "last_synced_date": last_synced_date.isoformat(),
            "bar_count": len(ordered),
            "updated_at": time.time(),
        },
    )
    return len(ordered)


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, retry_at.timestamp() - time.time())


async def _fetch_candles(
    client: httpx.AsyncClient,
    instrument_key: str,
    from_date: date,
    to_date: date,
    *,
    request_limiter: asyncio.Semaphore,
    pacing_lock: asyncio.Lock,
    next_request_at: list[float],
    stagger_seconds: float,
    max_retries: int,
    sleep: Any,
) -> list[dict[str, Any]]:
    encoded_key = quote(instrument_key, safe="")
    url = (
        f"{settings.upstox_api_base.rstrip('/')}/v2/historical-candle/"
        f"{encoded_key}/day/{to_date.isoformat()}/{from_date.isoformat()}"
    )
    for attempt in range(max_retries + 1):
        async with request_limiter:
            async with pacing_lock:
                now = time.monotonic()
                delay = max(0.0, next_request_at[0] - now)
                if delay:
                    await sleep(delay)
                next_request_at[0] = time.monotonic() + stagger_seconds
            response = await client.get(url)
        status = response.status_code
        if status == 429 or 500 <= status <= 599:
            if attempt >= max_retries:
                raise RuntimeError(
                    f"Upstox historical candle request exhausted retries "
                    f"after HTTP {status}."
                )
            retry_after = _retry_after_seconds(response.headers.get("Retry-After"))
            delay = retry_after if retry_after is not None else (
                RETRY_BASE_SECONDS * (2**attempt)
            )
            await sleep(delay)
            continue
        if status < 200 or status >= 300:
            if status in {400, 404}:
                raise UnsupportedInstrumentError(status)
            raise RuntimeError(f"Upstox historical candle request failed with HTTP {status}.")
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError) as error:
            raise ValueError("Upstox returned invalid historical candle JSON.") from error
        if not isinstance(payload, Mapping):
            raise ValueError("Upstox historical response must be a JSON object.")
        data = payload.get("data")
        candles = data.get("candles") if isinstance(data, Mapping) else None
        if candles is None and isinstance(payload.get("candles"), list):
            candles = payload["candles"]
        return normalize_upstox_candles(candles)
    raise RuntimeError("Historical candle request ended without a response.")


async def sync_daily_history(
    instrument_keys: Sequence[str],
    access_token: str,
    db_path: str | Path = STAGE0_DB_PATH,
    *,
    now: datetime | None = None,
    max_concurrent: int = MAX_CONCURRENT_REQUESTS,
    stagger_seconds: float = REQUEST_STAGGER_SECONDS,
    max_retries: int = MAX_RETRIES,
    lease_wait_seconds: float | None = None,
    sleep: Any = asyncio.sleep,
) -> dict[str, Any]:
    """Backfill or delta-sync selected equities, checkpointing each symbol."""
    if not isinstance(access_token, str) or not access_token.strip():
        raise ValueError("An Upstox access token is required for history sync.")
    if max_concurrent < 1:
        raise ValueError("Maximum concurrent history requests must be positive.")
    if (
        stagger_seconds < 0
        or max_retries < 0
        or (lease_wait_seconds is not None and lease_wait_seconds < 0)
    ):
        raise ValueError("Pacing, retries, and lease wait must be nonnegative.")
    keys = []
    seen_keys = set()
    for instrument_key in instrument_keys:
        key = canonical_equity_instrument_key(instrument_key)
        if key is None:
            logger.warning("Skipping malformed equity instrument key in history sync.")
            continue
        if key not in seen_keys:
            keys.append(key)
            seen_keys.add(key)
    target_date = latest_completed_ist_trading_date(now)
    if not keys:
        return {
            "target_date": target_date.isoformat(),
            "requested": 0,
            "synced": 0,
            "skipped": 0,
            "bar_counts": {},
        }
    init_history_sync(db_path)
    owner = _acquire_lease(db_path)
    if owner is None:
        deadline = (
            time.monotonic() + lease_wait_seconds
            if lease_wait_seconds is not None
            else None
        )
        while owner is None:
            if deadline is None:
                await sleep(LEASE_POLL_SECONDS)
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        "Timed out waiting for the daily history sync lease."
                    )
                await sleep(min(LEASE_POLL_SECONDS, remaining))
            owner = _acquire_lease(db_path)

    latest = target_date.isoformat()
    to_sync: list[tuple[str, date]] = []
    skipped: list[str] = []
    symbol_statuses: dict[str, str] = {}
    bar_counts: dict[str, int] = {}
    cached_histories: dict[str, dict[str, Any]] = {}
    try:
        if turso_is_configured():
            cached_histories = read_daily_equity_history_states(keys)
        for key in keys:
            if turso_is_configured():
                last_synced, count = _history_state(cached_histories.get(key))
            else:
                last_synced, count = _read_symbol_state(db_path, key)
            bar_counts[key] = count
            if last_synced == latest:
                skipped.append(key)
                symbol_statuses[key] = "SKIPPED"
                continue
            if count < MINIMUM_HISTORY_BARS or last_synced is None:
                from_date = target_date - timedelta(days=HISTORY_DAYS)
            else:
                try:
                    checkpoint = date.fromisoformat(last_synced)
                except ValueError as error:
                    raise ValueError(
                        f"Invalid history checkpoint for {key}: {last_synced!r}."
                    ) from error
                from_date = checkpoint - timedelta(days=3)
            to_sync.append((key, from_date))
        existing_keys = [
            key for key, _from_date in to_sync if key in cached_histories
        ]
        existing_histories = (
            read_daily_equity_histories(existing_keys)
            if turso_is_configured() and existing_keys
            else {}
        )
    except Exception:
        _release_lease(db_path, owner)
        raise

    semaphore = asyncio.Semaphore(max_concurrent)
    pacing_lock = asyncio.Lock()
    next_request_at = [0.0]
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {access_token.strip()}",
    }
    failures: dict[str, str] = {}
    completed: list[str] = []
    unsupported: list[str] = []
    try:
        async with httpx.AsyncClient(headers=headers, timeout=20.0) as client:

            async def sync_one(key: str, from_date: date) -> None:
                try:
                    candles = await _fetch_candles(
                        client,
                        key,
                        from_date,
                        target_date,
                        request_limiter=semaphore,
                        pacing_lock=pacing_lock,
                        next_request_at=next_request_at,
                        stagger_seconds=stagger_seconds,
                        max_retries=max_retries,
                        sleep=sleep,
                    )
                    bar_counts[key] = _store_symbol_history(
                        db_path,
                        key,
                        candles,
                        target_date,
                        existing_record=(
                            existing_histories.get(key, {})
                            if turso_is_configured()
                            else None
                        ),
                    )
                    completed.append(key)
                    symbol_statuses[key] = "SYNCED"
                except UnsupportedInstrumentError as error:
                    logger.warning(
                        "Skipping unsupported history symbol %s (HTTP %s).",
                        key,
                        error.status_code,
                    )
                    skipped.append(key)
                    unsupported.append(key)
                    symbol_statuses[key] = "UNSUPPORTED_SYMBOL"
                except (httpx.HTTPError, OSError, RuntimeError, ValueError) as error:
                    failures[key] = str(error)
                finally:
                    _renew_lease(db_path, owner)

            await asyncio.gather(
                *(sync_one(key, start_date) for key, start_date in to_sync)
            )
    finally:
        _release_lease(db_path, owner)

    result = {
        "target_date": latest,
        "requested": len(keys),
        "synced": len(completed),
        "skipped": len(skipped),
        "bar_counts": bar_counts,
        "synced_instrument_keys": completed,
        "skipped_instrument_keys": skipped,
        "unsupported_instrument_keys": unsupported,
        "symbol_statuses": symbol_statuses,
    }
    if failures:
        raise HistorySyncError(failures, len(completed))
    if to_sync and not completed:
        raise HistorySyncError(
            {"history_sync": "No queued symbols completed successfully."},
            0,
        )
    return result


def sync_daily_history_sync(
    instrument_keys: Sequence[str],
    access_token: str,
    db_path: str | Path = STAGE0_DB_PATH,
    **kwargs: Any,
) -> dict[str, Any]:
    """Synchronous entrypoint for explicit UI actions outside event loops."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(
            sync_daily_history(
                instrument_keys,
                access_token,
                db_path,
                **kwargs,
            )
        )
    raise RuntimeError(
        "sync_daily_history_sync cannot run inside an active event loop; await "
        "sync_daily_history instead."
    )


def load_cached_history_frames(
    db_path: str | Path,
    instrument_keys: Sequence[str],
    limit_bars: int = MINIMUM_HISTORY_BARS,
) -> dict[str, pd.DataFrame]:
    """Load latest shared OHLCV bars in ascending date order for Stage 2."""
    if limit_bars < 1:
        raise ValueError("History bar limit must be positive.")
    keys = list(dict.fromkeys(_canonical_instrument_key(key) for key in instrument_keys))
    if not keys:
        return {}
    if turso_is_configured():
        records = {}
        for start in range(0, len(keys), 500):
            records.update(read_daily_equity_histories(keys[start : start + 500]))
    else:
        with _memory_history_lock:
            records = {
                key: _memory_history[key]
                for key in keys
                if key in _memory_history
            }
    missing = [key for key in keys if key not in records]
    records.update(_read_legacy_local_histories(missing))
    result: dict[str, pd.DataFrame] = {}
    for key, record in records.items():
        candles = record.get("candles")
        if not isinstance(candles, list):
            continue
        rows = [
            candle
            for candle in candles[-limit_bars:]
            if isinstance(candle, dict)
        ]
        if rows:
            frame = pd.DataFrame(
                [
                    {
                        column: row[column]
                        for column in ("open", "high", "low", "close", "volume")
                    }
                    for row in rows
                ],
                columns=["open", "high", "low", "close", "volume"],
            )
            frame.attrs["_normalized_ohlcv"] = True
            if record.get("updated_at") is not None:
                frame.attrs["updated_at"] = record["updated_at"]
            result[key] = frame
    return result
