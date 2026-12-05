"""Lease-guarded producer jobs for the cached equity scanner."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import logging
import math
import threading
import time
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd

from core.config import configured_value
from services.cloud import turso_is_configured
from services.stage0_bootstrap import (
    get_fundamental_snapshots,
    read_stage0_cache,
    refresh_fundamentals_for_symbols,
    request_stage0_refresh,
)
from services.stage1_live_pulse import get_stage1_pulse_cached
from services.stage2_feature_gatekeeper import (
    GatekeeperConfig,
    compute_stage2_features,
)
from services.stage3_lazy_enrichment import (
    get_stage3_enrichment_cached,
    load_cached_stage3_enrichment,
)
from services.stage_cache import (
    acquire_pipeline_job,
    finish_pipeline_job,
    publish_equity_scanner_features,
    read_daily_equity_histories,
    read_equity_scanner_meta,
    read_equity_scanner_features,
)

_LOGGER = logging.getLogger(__name__)
_IST = ZoneInfo("Asia/Kolkata")
_JOB_LEASE_SECONDS = 60 * 60
_MEMORY_JOB_LOCKS: dict[str, threading.Lock] = {}
_MEMORY_JOB_LOCKS_GUARD = threading.Lock()
_UNIVERSE_KEY = "ALL_NSE_BSE"


def _job(job_key: str, operation: Any) -> Any:
    owner = uuid4().hex
    acquired = acquire_pipeline_job(
        job_key, owner, time.time(), time.time() + _JOB_LEASE_SECONDS
    )
    memory_lock = None
    if acquired is False or (acquired is None and turso_is_configured()):
        raise RuntimeError(f"Could not acquire the shared {job_key} lease.")
    if acquired is None:
        with _MEMORY_JOB_LOCKS_GUARD:
            memory_lock = _MEMORY_JOB_LOCKS.setdefault(job_key, threading.Lock())
        if not memory_lock.acquire(blocking=False):
            raise RuntimeError(f"Another worker owns the {job_key} lease.")
    try:
        result = operation()
    except Exception as error:
        if acquired is True:
            finish_pipeline_job(
                job_key, owner, finished_at=time.time(), error=str(error)
            )
        raise
    else:
        if acquired is True:
            finish_pipeline_job(job_key, owner, finished_at=time.time())
        return result
    finally:
        if memory_lock is not None and memory_lock.locked():
            memory_lock.release()


def _access_token() -> str:
    token = str(configured_value("UPSTOX_ANALYTICS_TOKEN", "") or "").strip()
    if not token:
        raise RuntimeError("UPSTOX_ANALYTICS_TOKEN is required for producer jobs.")
    return token


def _load_universe() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    snapshot = read_stage0_cache()
    if not isinstance(snapshot, dict) or not snapshot.get("universe"):
        future = request_stage0_refresh(force=True, hydrate_fundamentals=False)
        if future is not None:
            future.result()
        snapshot = read_stage0_cache()
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("universe"), list):
        raise RuntimeError("The Stage 0 NSE/BSE catalog is unavailable.")
    instruments = []
    seen = set()
    for source in snapshot["universe"]:
        if not isinstance(source, dict):
            continue
        if str(source.get("segment") or "").upper() not in {"NSE_EQ", "BSE_EQ"}:
            continue
        key = str(source.get("instrument_key") or source.get("key") or "")
        key = key.strip().upper().replace(":", "|")
        if not key or key in seen:
            continue
        seen.add(key)
        symbol = str(source.get("symbol") or source.get("trading_symbol") or "")
        symbol = symbol.strip().upper()
        if source.get("segment") == "BSE_EQ" and not symbol.endswith(".BO"):
            symbol += ".BO"
        instruments.append({**source, "instrument_key": key, "symbol": symbol})
    if not instruments:
        raise RuntimeError("Stage 0 contains no active NSE/BSE equities.")
    return instruments, snapshot


def execute_stage0_and_fundamentals_job() -> int:
    """Refresh Stage 0 and queue missing/stale fundamentals."""
    def run() -> int:
        try:
            future = request_stage0_refresh(force=True, hydrate_fundamentals=False)
            if future is not None:
                future.result()
        except Exception:
            if not isinstance(read_stage0_cache(), dict):
                raise
            _LOGGER.exception(
                "Scheduled Stage 0 refresh failed; retaining the persisted catalog."
            )
        instruments, _snapshot = _load_universe()
        symbols = list(
            dict.fromkeys(
                str(item.get("symbol") or "").strip().upper()
                for item in instruments
                if item.get("symbol")
            )
        )
        return refresh_fundamentals_for_symbols(symbols)

    return _job("equity_stage0_fundamentals", run)


def _history_frame(record: dict[str, Any] | None) -> pd.DataFrame:
    candles = record.get("candles") if isinstance(record, dict) else None
    if not isinstance(candles, list):
        candles = []
    rows = []
    for candle in candles:
        if isinstance(candle, dict):
            rows.append(candle)
        elif isinstance(candle, (list, tuple)) and len(candle) >= 6:
            rows.append(
                {
                    "date": candle[0],
                    "open": candle[1],
                    "high": candle[2],
                    "low": candle[3],
                    "close": candle[4],
                    "volume": candle[5],
                }
            )
    if not rows:
        return pd.DataFrame(
            columns=["date", "open", "high", "low", "close", "volume"]
        )
    return pd.DataFrame.from_records(rows)


def _prior_turnover(
    histories: dict[str, pd.DataFrame],
) -> dict[str, dict[str, float]]:
    output = {}
    for key, frame in histories.items():
        if frame.empty or not {"close", "volume"}.issubset(frame.columns):
            continue
        turnover = (
            pd.to_numeric(frame["close"], errors="coerce")
            * pd.to_numeric(frame["volume"], errors="coerce")
        ).tail(20).dropna()
        if not turnover.empty:
            output[key] = {"avg_20d_turnover": float(turnover.mean())}
    return output


def execute_full_universe_stage1_stage2_job() -> str:
    """Fetch full-universe quotes and publish an unfiltered feature snapshot."""
    def run() -> str:
        instruments, stage0 = _load_universe()
        token = _access_token()
        keys = [item["instrument_key"] for item in instruments]
        pulse = get_stage1_pulse_cached(
            instrument_keys=keys,
            access_token=token,
            session_state={},
            force_refresh=True,
        )
        quotes = pulse.get("quotes")
        if not isinstance(quotes, dict):
            raise RuntimeError("Stage 1 did not return a quote mapping.")

        history_records: dict[str, dict[str, Any]] = {}
        for start in range(0, len(keys), 100):
            history_records.update(
                read_daily_equity_histories(keys[start : start + 100])
            )
        histories = {
            key: _history_frame(history_records.get(key))
            for key in keys
        }
        symbols = list(dict.fromkeys(item["symbol"] for item in instruments))
        fundamentals = get_fundamental_snapshots(symbols)
        features = compute_stage2_features(
            instruments,
            quotes,
            histories,
            fundamentals_by_symbol=fundamentals,
            prior_metrics=_prior_turnover(histories),
            config=GatekeeperConfig(),
            market_regime={
                "nifty_price": (
                    (stage0.get("macro") or {}).get("^NSEI", {}).get("close")
                    if isinstance(stage0.get("macro"), dict)
                    else None
                ),
                "nifty_dma_200": (
                    (stage0.get("macro") or {}).get("^NSEI", {}).get("dma_200")
                    if isinstance(stage0.get("macro"), dict)
                    else None
                ),
            },
        )
        batch_id = datetime.now(_IST).strftime("%Y%m%d_%H%M%S_%f")
        rows = features.to_dict(orient="records")
        listings = [
            {
                "instrument_key": str(row["instrument_key"]),
                "symbol": str(row.get("ticker") or ""),
                "exchange": str(row.get("exchange") or "NSE").upper(),
            }
            for row in rows
            if row.get("instrument_key") and row.get("ticker")
        ]
        cached_enrichment = load_cached_stage3_enrichment(listings, token)
        for row in rows:
            payload = row.get("row_payload")
            payload = dict(payload) if isinstance(payload, dict) else {}
            enrichment = cached_enrichment.get(str(row.get("instrument_key") or ""))
            if isinstance(enrichment, dict):
                payload["enrichment"] = enrichment
            payload["macro"] = (
                dict(stage0.get("macro") or {})
                if isinstance(stage0.get("macro"), dict)
                else {}
            )
            payload["macro_fetched_at"] = stage0.get(
                "macro_updated_at", stage0.get("updated_at")
            )
            row["row_payload"] = payload
        stats = {
            "symbols": len(rows),
            "quotes": len(quotes),
            "stage2_passed": int(features["stage2_passed"].sum())
            if "stage2_passed" in features
            else 0,
            "history_available": int(features["history_bars"].ge(50).sum())
            if "history_bars" in features
            else 0,
        }
        if not publish_equity_scanner_features(
            batch_id, _UNIVERSE_KEY, rows, time.time(), stats
        ):
            raise RuntimeError("The complete scanner feature batch was not published.")
        meta = read_equity_scanner_meta(_UNIVERSE_KEY)
        stored = read_equity_scanner_features(batch_id, _UNIVERSE_KEY)
        if (
            not isinstance(meta, dict)
            or meta.get("active_batch_id") != batch_id
            or len(stored) != len(rows)
        ):
            raise RuntimeError("Published scanner feature batch failed verification.")
        return batch_id

    return _job("equity_full_universe_stage1_stage2", run)


def execute_priority_stage3_job() -> dict[str, int]:
    """Enrich F&O names and relaxed-baseline candidates, never the whole universe."""
    def run() -> dict[str, int]:
        token = _access_token()
        meta = read_equity_scanner_meta(_UNIVERSE_KEY)
        if not isinstance(meta, dict):
            return {"selected": 0, "completed": 0, "errors": 0}
        rows = read_equity_scanner_features(
            str(meta["active_batch_id"]), _UNIVERSE_KEY
        )
        selected = [
            row
            for row in rows
            if _number(row.get("is_fno")) == 1
            or (
                _number(row.get("ltp")) is not None
                and _number(row.get("ltp")) >= 10
                and _number(row.get("volume")) is not None
                and _number(row.get("volume")) >= 25_000
                and _number(row.get("adx_14")) is not None
                and _number(row.get("adx_14")) >= 14
            )
        ]
        cache_listings = [
            {
                "instrument_key": str(row["instrument_key"]),
                "symbol": str(row["ticker"]),
                "exchange": str(row.get("exchange") or "NSE").upper(),
            }
            for row in selected
        ]
        cached_enrichment = load_cached_stage3_enrichment(cache_listings, token)
        selected = [
            row
            for row in selected
            if not cached_enrichment.get(str(row["instrument_key"]), {}).get(
                "cache_fresh", False
            )
        ]
        selected.sort(
            key=lambda row: float(
                cached_enrichment.get(str(row["instrument_key"]), {}).get(
                    "fetched_at", 0
                )
                or 0
            )
        )
        completed = errors = 0
        enrichment_by_key = {
            key: value
            for key, value in cached_enrichment.items()
            if isinstance(value, dict)
        }

        def enrich(row: dict[str, Any]) -> tuple[str, dict[str, Any]]:
            exchange = str(row.get("exchange") or "NSE").upper()
            result = get_stage3_enrichment_cached(
                instrument_key=str(row["instrument_key"]),
                symbol=str(row["ticker"]),
                access_token=token,
                exchange=exchange,
                force_refresh=True,
                spot_price=_number(row.get("ltp")),
                is_fno_eligible=_number(row.get("is_fno")) == 1,
            )
            return str(row["instrument_key"]), result

        with ThreadPoolExecutor(max_workers=10, thread_name_prefix="equity-priority-stage3") as pool:
            future_to_row = {pool.submit(enrich, row): row for row in selected}
            for future in as_completed(future_to_row):
                try:
                    key, enrichment = future.result()
                except Exception:
                    errors += 1
                    _LOGGER.exception(
                        "Priority Stage 3 failed for %s",
                        future_to_row[future].get("ticker"),
                    )
                else:
                    enrichment_by_key[key] = enrichment
                    completed += 1
        latest_meta = read_equity_scanner_meta(_UNIVERSE_KEY)
        if (
            enrichment_by_key
            and isinstance(latest_meta, dict)
            and latest_meta.get("active_batch_id") == meta.get("active_batch_id")
        ):
            enriched_rows = read_equity_scanner_features(
                str(meta["active_batch_id"]), _UNIVERSE_KEY
            )
            for row in enriched_rows:
                enrichment = enrichment_by_key.get(str(row.get("instrument_key") or ""))
                if not isinstance(enrichment, dict):
                    continue
                payload = row.get("row_payload")
                payload = dict(payload) if isinstance(payload, dict) else {}
                payload["enrichment"] = enrichment
                row["row_payload"] = payload
            enriched_batch_id = (
                datetime.now(_IST).strftime("%Y%m%d_%H%M%S_%f")
                + "_stage3_"
                + uuid4().hex[:8]
            )
            if not publish_equity_scanner_features(
                enriched_batch_id,
                _UNIVERSE_KEY,
                enriched_rows,
                time.time(),
                latest_meta.get("stats")
                if isinstance(latest_meta.get("stats"), dict)
                else {},
            ):
                raise RuntimeError(
                    "Stage 3 enrichment was fetched but could not be published "
                    "in the scanner row payloads."
                )
            published_meta = read_equity_scanner_meta(_UNIVERSE_KEY)
            published_rows = read_equity_scanner_features(
                enriched_batch_id, _UNIVERSE_KEY
            )
            if (
                not isinstance(published_meta, dict)
                or published_meta.get("active_batch_id") != enriched_batch_id
                or len(published_rows) != len(enriched_rows)
            ):
                raise RuntimeError(
                    "The Stage 3-enriched scanner payload batch failed verification."
                )
        if errors:
            raise RuntimeError(
                f"Priority Stage 3 failed for {errors} of {len(selected)} selected stocks."
            )
        return {"selected": len(selected), "completed": completed, "errors": errors}

    return _job("equity_priority_stage3", run)


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None
