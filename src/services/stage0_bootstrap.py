"""Turso-backed Stage 0 bootstrap data and resumable fundamentals hydration."""

from __future__ import annotations

import gzip
import json
import logging
import os
import random
import sqlite3
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

import pandas as pd
import requests

from core.constants import ProjectPath
from features.equities.market_data import MarketDataError, fetch_bse_equity_master
from services.cloud import turso_is_configured
from services.stage_cache import (
    acquire_pipeline_lease,
    read_fundamental_record,
    read_fundamental_records,
    read_stage_cache,
    scan_stage_cache,
    release_pipeline_lease,
    renew_pipeline_lease,
    upsert_fundamental_record,
    write_stage_cache,
)
from services.stock_context_sources import json_value

logger = logging.getLogger(__name__)

UPSTOX_MASTER_URL = (
    "https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz"
)
MACRO_SYMBOLS = ("^INDIAVIX", "^NSEI", "INR=X", "BZ=F", "GC=F")
STAGE0_TTL_SECONDS = 12 * 60 * 60
FUNDAMENTALS_TTL_SECONDS = 7 * 24 * 60 * 60
FUNDAMENTALS_BATCH_SIZE = 15
FUNDAMENTALS_BATCH_DELAY = (2.5, 4.5)
RATE_LIMIT_PAUSE_SECONDS = 60
BOOTSTRAP_LEASE_SECONDS = 600
# Kept as a compatibility argument for callers; stage caches no longer use local files.
STAGE0_DB_PATH = Path(":memory:")
LEGACY_STAGE0_DB_PATH = Path(
    os.environ.get(
        "STAGE0_CACHE_PATH",
        str(ProjectPath.ROOT.value / ".stage0-cache.sqlite3"),
    )
).expanduser()

_bootstrap_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stage0-bootstrap")
_fundamentals_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stage0-fundamentals")
_bootstrap_lock = threading.Lock()
_bootstrap_future: Future | None = None
_fundamentals_lock = threading.Lock()
_fundamentals_future: Future | None = None
_memory_records: dict[str, dict[str, Any]] = {}
_memory_records_lock = threading.RLock()
_bootstrap_memory_lease: tuple[str, float] | None = None
_fundamentals_priority: dict[str, int] = {}
_fundamentals_priority_lock = threading.Lock()


def _read_record(key: str) -> dict[str, Any] | None:
    if key.startswith("fundamentals:"):
        symbol = key.removeprefix("fundamentals:")
        if turso_is_configured():
            return read_fundamental_record(symbol)
        with _memory_records_lock:
            return _memory_records.get(key)
    if turso_is_configured():
        cached = read_stage_cache("universe", key)
        return cached["payload"] if cached is not None else None
    with _memory_records_lock:
        return _memory_records.get(key)


def _write_record(key: str, payload: dict[str, Any], fetched_at: float | None = None) -> None:
    timestamp = time.time() if fetched_at is None else fetched_at
    if key.startswith("fundamentals:"):
        if turso_is_configured():
            upsert_fundamental_record({**payload, "updated_at": timestamp})
            return
        with _memory_records_lock:
            _memory_records[key] = payload
        return
    if turso_is_configured():
        write_stage_cache("universe", key, payload, timestamp)
        return
    with _memory_records_lock:
        _memory_records[key] = payload


def _read_records(prefix: str) -> list[dict[str, Any]]:
    if prefix == "fundamentals:":
        if turso_is_configured():
            return [
                {"cache_key": f"fundamentals:{record['symbol']}", "payload": record}
                for record in read_fundamental_records()
            ]
        with _memory_records_lock:
            return [
                {"cache_key": key, "payload": value, "fetched_at": 0.0}
                for key, value in _memory_records.items()
                if key.startswith(prefix)
            ]
    if turso_is_configured():
        return scan_stage_cache("universe", prefix)
    with _memory_records_lock:
        return [
            {"cache_key": key, "payload": value, "fetched_at": 0.0}
            for key, value in _memory_records.items()
            if key.startswith(prefix)
        ]


def read_stage0_cache() -> dict[str, Any] | None:
    """Return the shared Turso (or process-memory) Stage 0 snapshot."""
    record = _read_record("bootstrap:market_data")
    if not isinstance(record, dict):
        return None
    try:
        updated_at = float(record["updated_at"])
        universe_updated_at = float(record["universe_updated_at"])
        macro_updated_at = float(record["macro_updated_at"])
        server_epoch = int(record.get("server_epoch") or min(
            universe_updated_at, macro_updated_at
        ))
    except (KeyError, TypeError, ValueError):
        return None
    universe = record.get("universe")
    macro = record.get("macro")
    if not isinstance(universe, list) or not isinstance(macro, dict):
        return None
    return {
        "server_epoch": server_epoch,
        "updated_at": updated_at,
        "universe_updated_at": universe_updated_at,
        "macro_updated_at": macro_updated_at,
        "universe": universe,
        "macro": macro,
    }


def stage0_cache_is_fresh(snapshot: dict[str, Any] | None, *, now: float | None = None) -> bool:
    if not snapshot:
        return False
    age = (time.time() if now is None else now) - float(snapshot["updated_at"])
    return 0 <= age < STAGE0_TTL_SECONDS


def _acquire_bootstrap_lease() -> str | None:
    global _bootstrap_memory_lease
    owner = uuid4().hex
    now = time.time()
    if turso_is_configured():
        acquired = acquire_pipeline_lease(
            "lease:stage0_bootstrap",
            owner,
            now,
            now + BOOTSTRAP_LEASE_SECONDS,
        )
        if acquired is not None:
            return owner if acquired else None
    with _memory_records_lock:
        if _bootstrap_memory_lease and _bootstrap_memory_lease[1] > now:
            return None
        _bootstrap_memory_lease = (owner, now + BOOTSTRAP_LEASE_SECONDS)
        return owner


def _renew_bootstrap_lease(owner: str) -> None:
    global _bootstrap_memory_lease
    now = time.time()
    if turso_is_configured():
        renew_pipeline_lease(
            "lease:stage0_bootstrap", owner, now + BOOTSTRAP_LEASE_SECONDS
        )
    with _memory_records_lock:
        if _bootstrap_memory_lease and _bootstrap_memory_lease[0] == owner:
            _bootstrap_memory_lease = (owner, now + BOOTSTRAP_LEASE_SECONDS)


def _release_bootstrap_lease(owner: str) -> None:
    global _bootstrap_memory_lease
    if turso_is_configured():
        release_pipeline_lease("lease:stage0_bootstrap", owner)
    with _memory_records_lock:
        if _bootstrap_memory_lease and _bootstrap_memory_lease[0] == owner:
            _bootstrap_memory_lease = None


def _http_status(error: BaseException) -> int | None:
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    if status is not None:
        return int(status)
    for arg in getattr(error, "args", ()):
        status = getattr(arg, "status_code", None)
        if status is not None:
            return int(status)
    if "429" in str(error) or "too many requests" in str(error).lower():
        return 429
    return None


def _retry_after_rate_limit(operation: Callable[[], Any], *, label: str) -> Any:
    for attempt in range(3):
        try:
            return operation()
        except Exception as error:
            if _http_status(error) != 429 or attempt == 2:
                raise
            logger.warning("%s was rate limited; retrying after 60 seconds.", label)
            time.sleep(RATE_LIMIT_PAUSE_SECONDS)


def fetch_upstox_universe(
    *,
    get: Callable[..., Any] = requests.get,
) -> list[dict[str, Any]]:
    """Download and normalize the compressed Upstox EQ instrument master."""
    response = _retry_after_rate_limit(
        lambda: get(
            UPSTOX_MASTER_URL,
            headers={"Accept": "application/gzip, application/json"},
            timeout=(5, 30),
        ),
        label="Upstox instrument master",
    )
    response.raise_for_status()
    content = response.content
    if content[:2] == b"\x1f\x8b":
        content = gzip.decompress(content)
    try:
        rows = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("Upstox returned an invalid instrument master.") from error
    if not isinstance(rows, list):
        raise ValueError("Upstox instrument master must be a JSON array.")

    universe = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        segment = str(row.get("segment", "")).strip().upper()
        if segment not in {"NSE_EQ", "BSE_EQ"}:
            continue
        if str(row.get("instrument_type", "")).strip().upper() != "EQ":
            continue
        instrument_key = row.get("instrument_key")
        trading_symbol = row.get("trading_symbol")
        if not isinstance(instrument_key, str) or not instrument_key.strip():
            continue
        if not isinstance(trading_symbol, str) or not trading_symbol.strip():
            continue
        symbol = trading_symbol.strip().upper()
        if segment == "BSE_EQ" and not symbol.endswith(".BO"):
            symbol += ".BO"
        universe.append(
            {
                "symbol": symbol,
                "trading_symbol": trading_symbol.strip().upper(),
                "name": str(row.get("name") or trading_symbol).strip(),
                "isin": str(row.get("isin") or "").strip().upper(),
                "segment": segment,
                "instrument_key": instrument_key.strip(),
                "exchange_token": str(row.get("exchange_token") or ""),
                "lot_size": row.get("lot_size"),
                "tick_size": row.get("tick_size"),
            }
        )
    if not universe:
        raise ValueError("Upstox instrument master contains no NSE/BSE equity rows.")
    return universe


def _augment_bse_listings(
    universe: list[dict[str, Any]],
    bse_master: pd.DataFrame,
) -> list[dict[str, Any]]:
    """Include active BSE equities absent from the broker instrument master."""
    known_bse_isins = {
        str(item.get("isin") or "").strip().upper()
        for item in universe
        if str(item.get("segment") or "").strip().upper() == "BSE_EQ"
    }
    known_bse_keys = {
        str(item.get("instrument_key") or "").strip().upper()
        for item in universe
        if str(item.get("segment") or "").strip().upper() == "BSE_EQ"
    }
    additions = []
    for row in bse_master.to_dict(orient="records"):
        if str(row.get("Exchange") or "").strip().upper() != "BSE":
            continue
        isin = str(row.get("ISIN") or "").strip().upper()
        ticker = str(row.get("Ticker") or row.get("Symbol") or "").strip().upper()
        ticker = ticker.removesuffix(".BO")
        if not isin or not ticker or ticker in {"NAN", "NONE"}:
            continue
        instrument_key = f"BSE_EQ|{isin}"
        if isin in known_bse_isins or instrument_key in known_bse_keys:
            continue
        additions.append(
            {
                "symbol": f"{ticker}.BO",
                "trading_symbol": ticker,
                "name": str(row.get("Company") or ticker).strip(),
                "isin": isin,
                "segment": "BSE_EQ",
                "instrument_type": "EQ",
                "instrument_key": instrument_key,
                "exchange_token": str(row.get("Code") or ""),
                "lot_size": 1,
                "tick_size": None,
            }
        )
        known_bse_isins.add(isin)
        known_bse_keys.add(instrument_key)
    return [*universe, *additions]


def _download_macro() -> dict[str, dict[str, Any]]:
    import yfinance as yf

    frame = yf.download(
        tickers=list(MACRO_SYMBOLS),
        period="1y",
        interval="1d",
        group_by="ticker",
        progress=False,
        threads=False,
        auto_adjust=False,
    )
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        raise ValueError("Yahoo Finance returned no macro anchor history.")
    output: dict[str, dict[str, Any]] = {}
    for symbol in MACRO_SYMBOLS:
        try:
            if isinstance(frame.columns, pd.MultiIndex):
                symbol_frame = frame[symbol]
            else:
                symbol_frame = frame
            if "Close" not in symbol_frame:
                continue
            close = pd.to_numeric(symbol_frame["Close"], errors="coerce").dropna()
            if close.empty:
                continue
            observed_at = close.index[-1]
            if hasattr(observed_at, "isoformat"):
                observed_at = observed_at.isoformat()
            anchor = {
                "close": float(close.iloc[-1]),
                "observed_at": str(observed_at),
            }
            if symbol == "^NSEI":
                dma_200 = close.rolling(window=200, min_periods=200).mean().iloc[-1]
                anchor["dma_200"] = (
                    float(dma_200) if pd.notna(dma_200) else None
                )
            output[symbol] = anchor
        except (KeyError, TypeError, ValueError, IndexError):
            output[symbol] = {"close": None, "observed_at": None}
    if not any(anchor["close"] is not None for anchor in output.values()):
        raise ValueError("Yahoo Finance returned no valid macro anchor closes.")
    for symbol in MACRO_SYMBOLS:
        output.setdefault(
            symbol,
            {
                "close": None,
                "observed_at": None,
                **({"dma_200": None} if symbol == "^NSEI" else {}),
            },
        )
    return output


def fetch_macro_anchors() -> dict[str, dict[str, Any]]:
    return _retry_after_rate_limit(_download_macro, label="Yahoo macro anchors")


def _save_bootstrap(
    universe: list[dict[str, Any]],
    macro: dict[str, Any],
    *,
    macro_updated_at: float | None = None,
) -> None:
    now = time.time()
    macro_updated_at = macro_updated_at if macro_updated_at is not None else now
    server_epoch = int(min(now, macro_updated_at))
    existing = read_stage0_cache()
    macro_timestamp = (
        macro_updated_at
        if macro_updated_at is not None
        else now
    )
    snapshot = {
        "server_epoch": server_epoch,
        "updated_at": min(now, macro_timestamp),
        "universe_updated_at": now,
        "macro_updated_at": macro_timestamp,
        "universe": universe,
        "macro": macro,
    }
    if macro_updated_at is not None and existing:
        snapshot["macro"] = existing["macro"]
    _write_record("bootstrap:market_data", snapshot, now)
    enqueue_fundamentals(universe)
    start_fundamentals_worker()


def _refresh_bootstrap(owner: str) -> None:
    try:
        try:
            universe = fetch_upstox_universe()
        except (OSError, RuntimeError, TimeoutError, ValueError) as error:
            logger.warning(
                "Upstox instrument master unavailable; trying the BSE listing feed: %s",
                error,
            )
            universe = []
        try:
            bse_master = fetch_bse_equity_master()
        except MarketDataError as error:
            if not universe:
                raise RuntimeError(
                    "Neither the Upstox instrument master nor the BSE listing feed "
                    "is available."
                ) from error
            logger.warning(
                "BSE listing feed unavailable; retaining Upstox BSE listings: %s",
                error,
            )
        else:
            universe = _augment_bse_listings(universe, bse_master)
        if not universe:
            raise RuntimeError("The exchange feeds returned no equity listings.")
        _renew_bootstrap_lease(owner)
        macro_updated_at = None
        try:
            macro = fetch_macro_anchors()
        except Exception:
            logger.exception("Stage 0 macro-anchor refresh failed.")
            cached = read_stage0_cache()
            if not cached:
                raise
            macro = cached["macro"]
            macro_updated_at = cached["macro_updated_at"]
        _save_bootstrap(universe, macro, macro_updated_at=macro_updated_at)
    finally:
        _release_bootstrap_lease(owner)


def request_stage0_refresh(*, force: bool = False) -> Future | None:
    """Schedule one shared refresh; stale cached data remains available to sessions."""
    global _bootstrap_future
    snapshot = read_stage0_cache()
    if not force and stage0_cache_is_fresh(snapshot):
        return None
    with _bootstrap_lock:
        if _bootstrap_future is not None and not _bootstrap_future.done():
            return _bootstrap_future
        owner = _acquire_bootstrap_lease()
        if owner is None:
            return _bootstrap_future
        _bootstrap_future = _bootstrap_executor.submit(_refresh_bootstrap, owner)
        _bootstrap_future.add_done_callback(_log_bootstrap_result)
        return _bootstrap_future


def _log_bootstrap_result(future: Future) -> None:
    error = future.exception()
    if error is not None:
        logger.error(
            "Stage 0 bootstrap refresh failed: %s",
            error,
            exc_info=(type(error), error, error.__traceback__),
        )


def _extract_fundamental_payload(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        value = {}
    fields = {
        "financialData": (
            "currentPrice",
            "targetMeanPrice",
            "totalRevenue",
            "grossMargins",
            "operatingMargins",
            "profitMargins",
            "returnOnEquity",
            "returnOnAssets",
            "revenueGrowth",
            "earningsGrowth",
            "operatingCashflow",
            "capitalAdequacyRatio",
            "freeCashflow",
            "totalCash",
            "totalDebt",
            "debtToEquity",
        ),
        "defaultKeyStatistics": (
            "trailingEps",
            "trailingPE",
            "forwardEps",
            "forwardPE",
            "pegRatio",
            "priceToBook",
            "enterpriseToEbitda",
            "mostRecentQuarter",
            "sharesOutstanding",
            "floatShares",
            "shortPercentOfFloat",
            "piotroskiFScore",
        ),
        "summaryProfile": ("sector", "industry", "longBusinessSummary"),
        "calendarEvents": ("exDividendDate", "earnings"),
    }
    extracted: dict[str, Any] = {}
    for module_name, names in fields.items():
        module = value.get(module_name)
        if not isinstance(module, dict):
            extracted[module_name] = {}
            continue
        extracted[module_name] = {
            name: module[name]
            for name in names
            if name in module
        }
    return extracted


def enqueue_fundamentals(universe: list[dict[str, Any]]) -> int:
    """Queue symbol fundamentals in the shared market-data cache."""
    now = time.time()
    queued = 0
    for row in universe:
        if not isinstance(row, dict) or not isinstance(row.get("symbol"), str):
            continue
        symbol = row["symbol"].strip().upper()
        if not symbol:
            continue
        key = f"fundamentals:{symbol}"
        current = _read_record(key) or {}
        updated_at = current.get("last_updated")
        lease_until = current.get("lease_until")
        retry_after = current.get("retry_after")
        if (
            current.get("status") == "COMPLETED"
            and updated_at is not None
            and float(updated_at) > now - FUNDAMENTALS_TTL_SECONDS
        ):
            continue
        if (
            current.get("status") == "IN_PROGRESS"
            and lease_until is not None
            and float(lease_until) > now
        ):
            continue
        if (
            current.get("status") == "PENDING"
            and retry_after is not None
            and float(retry_after) > now
        ):
            continue
        _write_record(
            key,
            {
                **current,
                "symbol": symbol,
                "instrument_key": row.get("instrument_key")
                or current.get("instrument_key"),
                "status": "PENDING",
                "retry_after": None,
                "error": None,
                "lease_until": None,
            },
            now,
        )
        queued += 1
    return queued


def _next_fundamentals_batch() -> list[tuple[str, str | None]]:
    now = time.time()
    records = sorted(_read_records("fundamentals:"), key=lambda row: row["cache_key"])
    with _fundamentals_priority_lock:
        priority = dict(_fundamentals_priority)
    records.sort(
        key=lambda entry: (
            priority.get(str(entry["payload"].get("symbol") or ""), len(priority)),
            entry["cache_key"],
        )
    )
    batch = []
    for entry in records:
        record = entry["payload"]
        symbol = str(record.get("symbol") or "")
        lease_until = record.get("lease_until")
        eligible = (
            record.get("status") == "PENDING"
            and (record.get("retry_after") is None or float(record["retry_after"]) <= now)
        ) or (
            record.get("status") == "IN_PROGRESS"
            and (lease_until is None or float(lease_until) <= now)
        )
        if not eligible or not symbol:
            continue
        lease_owner = None
        if turso_is_configured():
            lease_key = f"lease:fundamentals:{symbol}"
            candidate_owner = uuid4().hex
            acquired = acquire_pipeline_lease(
                lease_key, candidate_owner, now, now + 300
            )
            if acquired is not True:
                continue
            lease_owner = candidate_owner
        record.update(
            {
                "status": "IN_PROGRESS",
                "lease_until": now + 300,
                "lease_owner": lease_owner,
            }
        )
        _write_record(entry["cache_key"], record, now)
        batch.append((symbol, record.get("instrument_key")))
        if len(batch) >= FUNDAMENTALS_BATCH_SIZE:
            break
    return batch


def _fundamentals_next_wake_at() -> float | None:
    wake_times = []
    for entry in _read_records("fundamentals:"):
        record = entry["payload"]
        field = "lease_until" if record.get("status") == "IN_PROGRESS" else "retry_after"
        value = record.get(field)
        if value is not None:
            wake_times.append(float(value))
    return min(wake_times) if wake_times else None


def _mark_fundamentals_retry(batch: list[tuple[str, str | None]], error: str, delay: float) -> None:
    now = time.time()
    for symbol, _ in batch:
        key = f"fundamentals:{symbol}"
        record = _read_record(key) or {"symbol": symbol}
        lease_owner = record.get("lease_owner")
        record.update(
            {
                "status": "PENDING",
                "attempts": int(record.get("attempts") or 0) + 1,
                "retry_after": now + delay,
                "error": error[:500],
                "lease_until": None,
                "lease_owner": None,
            }
        )
        _write_record(key, record, now)
        if lease_owner:
            release_pipeline_lease(f"fundamentals:{symbol}", lease_owner)


def _save_fundamentals_batch(
    batch: list[tuple[str, str | None]], results: Any
) -> None:
    now = time.time()
    for symbol, _ in batch:
        yahoo_symbol = (
            symbol if symbol.endswith((".NS", ".BO")) else f"{symbol}.NS"
        )
        value = results.get(yahoo_symbol) if isinstance(results, dict) else None
        if value is None and isinstance(results, dict):
            value = results.get(symbol.removesuffix(".NS"))
        payload = _extract_fundamental_payload(value)
        key = f"fundamentals:{symbol}"
        record = _read_record(key) or {"symbol": symbol}
        lease_owner = record.get("lease_owner")
        record.update(
            {
                "status": "COMPLETED",
                "attempts": int(record.get("attempts") or 0) + 1,
                "retry_after": None,
                "last_updated": now,
                "data": json_value(payload),
                "error": None,
                "lease_until": None,
                "lease_owner": None,
            }
        )
        _write_record(key, record, now)
        if lease_owner:
            release_pipeline_lease(f"fundamentals:{symbol}", lease_owner)


def _fetch_yahooquery_batch(batch: list[tuple[str, str | None]]) -> Any:
    from yahooquery import Ticker

    symbols = [
        symbol if symbol.endswith((".NS", ".BO")) else f"{symbol}.NS"
        for symbol, _ in batch
    ]
    results = Ticker(" ".join(symbols), asynchronous=False, progress=False).get_modules(
        [
            "financialData",
            "defaultKeyStatistics",
            "summaryProfile",
            "calendarEvents",
        ]
    )
    if isinstance(results, dict):
        error = next(
            (
                value
                for value in results.values()
                if isinstance(value, str)
                and ("429" in value or "too many requests" in value.lower())
            ),
            None,
        )
        if error:
            raise requests.HTTPError(error, response=requests.Response())
    return results


def _run_fundamentals_queue(
    *,
    fetch_batch: Callable[[list[tuple[str, str | None]]], Any] = _fetch_yahooquery_batch,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    delay = FUNDAMENTALS_BATCH_DELAY
    while True:
        batch = _next_fundamentals_batch()
        if not batch:
            next_wake_at = _fundamentals_next_wake_at()
            if next_wake_at is None:
                return
            sleep(max(1, min(30, next_wake_at - time.time())))
            continue
        try:
            results = fetch_batch(batch)
            _save_fundamentals_batch(batch, results)
        except Exception as error:
            if _http_status(error) == 429:
                _mark_fundamentals_retry(batch, "HTTP 429; waiting before retry.", RATE_LIMIT_PAUSE_SECONDS)
                sleep(RATE_LIMIT_PAUSE_SECONDS)
                continue
            logger.exception("Fundamentals batch failed.")
            _mark_fundamentals_retry(batch, str(error), 60)
            sleep(60)
            continue
        sleep(random.uniform(*delay))


def start_fundamentals_worker() -> Future | None:
    """Resume the shared Turso fundamentals queue in one process worker."""
    global _fundamentals_future
    with _fundamentals_lock:
        if _fundamentals_future is not None and not _fundamentals_future.done():
            return _fundamentals_future
        _fundamentals_future = _fundamentals_executor.submit(_run_fundamentals_queue)
        return _fundamentals_future


def prioritize_fundamentals(symbols: list[str]) -> int:
    """Queue and prioritize the selected symbols ahead of the full universe."""
    normalized = list(
        dict.fromkeys(
            symbol.strip().upper().removesuffix(".NS")
            for symbol in symbols
            if isinstance(symbol, str) and symbol.strip()
        )
    )
    normalized = [symbol for symbol in normalized if symbol]
    if not normalized:
        return 0

    priority = {symbol: index for index, symbol in enumerate(normalized)}
    with _fundamentals_priority_lock:
        _fundamentals_priority.clear()
        _fundamentals_priority.update(priority)

    queued = enqueue_fundamentals([{"symbol": symbol} for symbol in normalized])
    start_fundamentals_worker()
    return queued


def get_fundamental_snapshot(symbol: str) -> dict[str, Any] | None:
    """Return completed cached data, or None while it is pending/unavailable."""
    normalized = symbol.strip().upper()
    record = _read_record(f"fundamentals:{normalized}")
    data = record.get("data") if isinstance(record, dict) else None
    if not record or record.get("status") != "COMPLETED" or not isinstance(data, dict):
        return None
    return data


def get_fundamental_snapshots(symbols: list[str]) -> dict[str, dict[str, Any]]:
    """Read completed fundamentals for scanner symbols from Turso."""
    normalized = list(
        dict.fromkeys(
            symbol.strip().upper()
            for symbol in symbols
            if isinstance(symbol, str) and symbol.strip()
        )
    )
    if not normalized:
        return {}
    keys = [f"fundamentals:{symbol}" for symbol in normalized]
    if turso_is_configured():
        cached = {
            f"fundamentals:{record['symbol']}": {"payload": record}
            for record in read_fundamental_records()
            if record["symbol"] in normalized
        }
    else:
        cached = {
            key: {"payload": record}
            for key in keys
            if (record := _read_record(key)) is not None
        }
    results = {
        symbol: cached[f"fundamentals:{symbol}"]["payload"]["data"]
        for symbol in normalized
        if f"fundamentals:{symbol}" in cached
        and cached[f"fundamentals:{symbol}"]["payload"].get("status") == "COMPLETED"
        and isinstance(cached[f"fundamentals:{symbol}"]["payload"].get("data"), dict)
    }
    missing = [symbol for symbol in normalized if symbol not in results]
    if missing and LEGACY_STAGE0_DB_PATH.is_file():
        connection = sqlite3.connect(
            f"file:{LEGACY_STAGE0_DB_PATH.as_posix()}?mode=ro",
            uri=True,
        )
        try:
            placeholders = ",".join("?" for _ in missing)
            rows = connection.execute(
                "SELECT symbol, data_json FROM fundamentals_queue "
                f"WHERE status = 'COMPLETED' AND data_json IS NOT NULL "
                f"AND symbol IN ({placeholders})",
                missing,
            ).fetchall()
        except sqlite3.Error:
            logger.exception(
                "Could not read legacy local fundamentals cache at %s.",
                LEGACY_STAGE0_DB_PATH,
            )
        else:
            for symbol, data_json in rows:
                try:
                    data = json.loads(data_json)
                except (TypeError, ValueError, json.JSONDecodeError):
                    logger.warning(
                        "Ignoring invalid legacy fundamentals payload for %s.",
                        symbol,
                    )
                    continue
                if isinstance(data, dict):
                    results[str(symbol)] = data
        finally:
            connection.close()
    return results


def get_fundamentals_status(symbol: str) -> str:
    record = _read_record(f"fundamentals:{symbol.strip().upper()}")
    return str(record.get("status")) if record else "PENDING"


def universe_frame(universe: list[dict[str, Any]] | None = None) -> pd.DataFrame:
    """Adapt Upstox master records to the equity scanner's existing table contract."""
    if universe is None:
        snapshot = read_stage0_cache()
        universe = snapshot["universe"] if snapshot else []
    by_isin: dict[str, dict[str, Any]] = {}
    without_isin = []
    for item in universe:
        if not isinstance(item, dict):
            continue
        isin = str(item.get("isin") or "")
        if not isin:
            without_isin.append(item)
            continue
        existing = by_isin.get(isin)
        if (
            existing is None
            or item.get("segment") == "NSE_EQ"
            and existing.get("segment") != "NSE_EQ"
        ):
            by_isin[isin] = item
    rows = []
    for item in (*by_isin.values(), *without_isin):
        isin = str(item.get("isin") or "")
        rows.append(
            {
                "Symbol": item.get("symbol", ""),
                "Company": item.get("name", item.get("symbol", "")),
                "ISIN": isin,
                "Exchange": "NSE" if item.get("segment") == "NSE_EQ" else "BSE",
                "Instrument_Key": item.get("instrument_key", ""),
            }
        )
    return pd.DataFrame(
        rows,
        columns=["Symbol", "Company", "ISIN", "Exchange", "Instrument_Key"],
    )


def fundamentals_queue_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for entry in _read_records("fundamentals:"):
        status = str(entry["payload"].get("status") or "PENDING")
        counts[status] = counts.get(status, 0) + 1
    return counts
