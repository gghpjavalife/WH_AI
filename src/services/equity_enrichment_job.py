"""Refresh Stage 3 enrichment for every NSE/BSE listing in the shared master."""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import sys
import time
from typing import Any
from uuid import uuid4

from core.config import configured_value
from services.cloud import execute_turso_query, turso_is_configured
from services.stage0_bootstrap import (
    STAGE0_DB_PATH,
    read_stage0_cache,
    request_stage0_refresh,
    save_stage0_fno_tags,
)
from services.stage3_lazy_enrichment import (
    _cache_key as stage3_cache_key,
    get_stage3_enrichment_cached,
)
from services.stage_cache import (
    acquire_pipeline_job,
    finish_pipeline_job,
    read_stage_cache,
)

_WEEKLY_CACHE_TTL_SECONDS = 6 * 24 * 60 * 60
_MAX_WORKERS = 10
_BATCH_SIZE = 100


def _database_preflight() -> None:
    if not turso_is_configured():
        raise RuntimeError(
            "Configure TURSO_PRIMARY_DB_URL and TURSO_AUTH_TOKEN as GitHub secrets."
        )
    rows = execute_turso_query("SELECT 1 AS connected")
    if not rows or rows[0].get("connected") != 1:
        raise RuntimeError("The configured Turso database did not pass its health check.")


def _load_universe() -> list[dict[str, Any]]:
    snapshot = read_stage0_cache()
    if not isinstance(snapshot, dict) or not snapshot.get("universe"):
        future = request_stage0_refresh(force=True, hydrate_fundamentals=False)
        if future is not None:
            future.result()
        snapshot = read_stage0_cache()
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("universe"), list):
        raise RuntimeError("The NSE/BSE Stage 0 instrument master is unavailable.")

    listings: dict[str, dict[str, Any]] = {}
    for instrument in snapshot["universe"]:
        if not isinstance(instrument, dict):
            continue
        segment = str(instrument.get("segment") or "").strip().upper()
        if segment not in {"NSE_EQ", "BSE_EQ"}:
            continue
        instrument_key = str(
            instrument.get("instrument_key") or instrument.get("key") or ""
        ).strip().upper().replace(":", "|")
        symbol = str(
            instrument.get("symbol") or instrument.get("trading_symbol") or ""
        ).strip().upper()
        if segment == "BSE_EQ" and symbol and not symbol.endswith(".BO"):
            symbol += ".BO"
        if not instrument_key or not symbol:
            raise RuntimeError("Stage 0 contains an equity listing without a key or symbol.")
        listings[instrument_key] = {
            **instrument,
            "instrument_key": instrument_key,
            "symbol": symbol,
            "segment": segment,
        }
    if not listings:
        raise RuntimeError("The Stage 0 master contains no NSE/BSE equity listings.")
    return list(listings.values())


def _refresh_listing(
    instrument: dict[str, Any], access_token: str
) -> tuple[str, str]:
    instrument_key = instrument["instrument_key"]
    symbol = instrument["symbol"]
    exchange = "BSE" if instrument["segment"] == "BSE_EQ" else "NSE"
    payload = get_stage3_enrichment_cached(
        db_path=STAGE0_DB_PATH,
        instrument_key=instrument_key,
        symbol=symbol,
        access_token=access_token,
        exchange=exchange,
        ttl_seconds=_WEEKLY_CACHE_TTL_SECONDS,
        force_refresh=True,
        is_fno_eligible=(
            instrument.get("is_fno")
            if isinstance(instrument.get("is_fno"), bool)
            else None
        ),
    )
    cache_key = stage3_cache_key(
        instrument_key,
        symbol,
        exchange,
        access_token,
    )
    persisted = read_stage_cache("stock_enrichment", cache_key)
    if persisted is None:
        raise RuntimeError(f"Enrichment for {symbol} was not persisted to Turso.")
    source = str(payload.get("cache_source") or "UNKNOWN")
    return symbol, source


def _run_weekly_enrichment() -> tuple[int, int]:
    access_token = str(configured_value("UPSTOX_ANALYTICS_TOKEN", "")).strip()
    if not access_token:
        raise RuntimeError("Configure UPSTOX_ANALYTICS_TOKEN as a GitHub secret.")

    listings = _load_universe()
    print(f"Stage 3 weekly refresh: {len(listings)} NSE/BSE listing(s).", flush=True)
    completed = 0
    sources: Counter[str] = Counter()
    failures: Counter[str] = Counter()
    fno_tags: dict[str, bool] = {}
    for start in range(0, len(listings), _BATCH_SIZE):
        batch = listings[start : start + _BATCH_SIZE]
        with ThreadPoolExecutor(
            max_workers=_MAX_WORKERS,
            thread_name_prefix="weekly-equity-enrichment",
        ) as executor:
            futures = {
                executor.submit(_refresh_listing, instrument, access_token): instrument
                for instrument in batch
            }
            for future in as_completed(futures):
                instrument = futures[future]
                try:
                    _, source = future.result()
                    payload = read_stage_cache(
                        "stock_enrichment",
                        stage3_cache_key(
                            instrument["instrument_key"],
                            instrument["symbol"],
                            "BSE" if instrument["segment"] == "BSE_EQ" else "NSE",
                            access_token,
                        ),
                    )
                    derivatives = (
                        payload.get("payload", {}).get("derivatives")
                        if isinstance(payload, dict)
                        else None
                    )
                    eligible = (
                        derivatives.get("is_fno_eligible")
                        if isinstance(derivatives, dict)
                        else None
                    )
                    if isinstance(eligible, bool):
                        fno_tags[instrument["instrument_key"]] = eligible
                except Exception as error:
                    failures[type(error).__name__] += 1
                    print(
                        f"Stage 3 failed for {instrument['symbol']} "
                        f"({instrument['instrument_key']}): {error}",
                        file=sys.stderr,
                        flush=True,
                    )
                    continue
                completed += 1
                sources[source] += 1
        print(
            f"Stage 3 progress: {min(start + len(batch), len(listings))}/"
            f"{len(listings)} examined; {completed} persisted.",
            flush=True,
        )

    save_stage0_fno_tags(fno_tags)
    print(
        f"Stage 3 complete: {completed}/{len(listings)} persisted; "
        f"sources={dict(sources)}; failures={dict(failures)}.",
        flush=True,
    )
    if failures:
        raise RuntimeError(
            f"Stage 3 failed for {sum(failures.values())} listing(s); "
            "successful records remain persisted and can be resumed on rerun."
        )
    return completed, len(listings)


def run_weekly_enrichment() -> tuple[int, int]:
    _database_preflight()
    if not turso_is_configured():
        return _run_weekly_enrichment()
    owner = uuid4().hex
    acquired = acquire_pipeline_job(
        "equity_enrichment_weekly",
        owner,
        time.time(),
        time.time() + 6 * 60 * 60,
    )
    if acquired is not True:
        raise RuntimeError("Another worker already owns the weekly enrichment lease.")
    try:
        result = _run_weekly_enrichment()
    except Exception as error:
        finish_pipeline_job(
            "equity_enrichment_weekly",
            owner,
            finished_at=time.time(),
            error=str(error),
        )
        raise
    finish_pipeline_job(
        "equity_enrichment_weekly",
        owner,
        finished_at=time.time(),
    )
    return result


def main() -> int:
    try:
        run_weekly_enrichment()
    except Exception as error:
        print(f"Weekly Stage 3 refresh failed: {error}", file=sys.stderr)
        return 1
    print("Weekly Stage 3 refresh completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
