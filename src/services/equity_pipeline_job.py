"""Headless entry point for the scheduled equity data pipeline."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from queue import Queue
import sys
import time
from typing import Any
from uuid import uuid4

from core.config import configured_value
from features.equities.pipeline import (
    _nifty_market_regime,
    _stage2_batch_worker,
    _stage3_batch_worker,
    _stage2_table_rows,
)
from services.cloud import execute_turso_query, turso_is_configured
from services.stage0_bootstrap import (
    refresh_fundamentals_for_symbols,
    read_stage0_cache,
    request_stage0_refresh,
    save_stage0_fno_tags,
)
from services.stage0_bootstrap import get_fundamental_snapshots
from services.stage0_history_sync import HistorySyncError, sync_daily_history_sync
from services.stage1_live_pulse import (
    _cache_key as stage1_cache_key,
    get_stage1_pulse_cached,
)
from services.stage2_feature_gatekeeper import GatekeeperConfig
from services.stage3_lazy_enrichment import _cache_key as stage3_cache_key
from services.stage_cache import (
    acquire_pipeline_job,
    finish_pipeline_job,
    read_equity_scanner_snapshot,
    read_stage_cache,
    publish_equity_scanner_snapshot,
)


def _load_all_equity_listings() -> tuple[list[dict[str, Any]], dict[str, Any]]:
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
        if str(instrument.get("segment") or "").strip().upper() not in {
            "NSE_EQ",
            "BSE_EQ",
        }:
            continue
        instrument_key = str(
            instrument.get("instrument_key") or instrument.get("key") or ""
        ).strip().upper().replace(":", "|")
        symbol = str(
            instrument.get("symbol") or instrument.get("trading_symbol") or ""
        ).strip().upper()
        if not instrument_key or not symbol:
            raise RuntimeError("Stage 0 contains an equity listing without a key or symbol.")
        if instrument.get("segment") == "BSE_EQ" and not symbol.endswith(".BO"):
            symbol += ".BO"
        listings[instrument_key] = {
            **instrument,
            "instrument_key": instrument_key,
            "symbol": symbol,
        }
    if not listings:
        raise RuntimeError("The Stage 0 master contains no NSE/BSE equity listings.")
    return list(listings.values()), snapshot


def _database_preflight() -> None:
    if not turso_is_configured():
        raise RuntimeError(
            "Configure TURSO_PRIMARY_DB_URL and TURSO_AUTH_TOKEN as GitHub secrets."
        )
    rows = execute_turso_query("SELECT 1 AS connected")
    if not rows or rows[0].get("connected") != 1:
        raise RuntimeError("The configured Turso database did not pass its health check.")


def _stage1(
    instrument_keys: list[str], access_token: str
) -> dict[str, Any]:
    pulse = get_stage1_pulse_cached(
        instrument_keys=instrument_keys,
        access_token=access_token,
        session_state={},
        force_refresh=True,
    )
    cache_key, _ = stage1_cache_key(instrument_keys)
    if read_stage_cache("live_pulse", cache_key) is None:
        raise RuntimeError("Stage 1 quotes were not persisted to Turso.")
    quotes = pulse.get("quotes")
    if not isinstance(quotes, dict):
        raise RuntimeError("Stage 1 returned an invalid quote snapshot.")
    if len(quotes) != len(instrument_keys):
        print(
            f"Stage 1: {len(quotes)}/{len(instrument_keys)} listings have quotes; "
            "missing quotes remain unknown."
        )
    return pulse


def _stage2(
    instruments: list[dict[str, Any]],
    quotes: dict[str, Any],
    market_regime: dict[str, float | None],
) -> list[Any]:
    result = _stage2_batch_worker(
        instruments,
        quotes,
        GatekeeperConfig(),
        market_regime,
        Queue(),
        [
            str(item.get("symbol") or item.get("trading_symbol") or "")
            .strip()
            .upper()
            for item in instruments
        ],
    )
    if result.get("db_timestamp") is None:
        raise RuntimeError("Stage 2 decisions were not persisted to Turso.")
    decisions = result.get("decisions")
    if not isinstance(decisions, list):
        raise RuntimeError("Stage 2 did not return a decision list.")
    return decisions


def _stage3(
    decisions: list[Any],
    instruments: list[dict[str, Any]],
    quotes: dict[str, Any],
    access_token: str,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    results, errors = _stage3_batch_worker(
        decisions,
        instruments,
        quotes,
        access_token,
        Queue(),
    )
    instruments_by_key = {
        str(item.get("instrument_key") or item.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|"): item
        for item in instruments
    }
    for instrument_key in results:
        instrument = instruments_by_key.get(instrument_key)
        if instrument is None:
            raise RuntimeError(
                f"Stage 3 returned an unknown instrument key: {instrument_key}."
            )
        symbol = str(
            instrument.get("symbol")
            or instrument.get("trading_symbol")
            or ""
        ).strip().upper()
        if instrument.get("segment") == "BSE_EQ" and not symbol.endswith(".BO"):
            symbol += ".BO"
        exchange = "BSE" if instrument.get("segment") == "BSE_EQ" else "NSE"
        cache_key = stage3_cache_key(
            instrument_key,
            symbol,
            exchange,
            access_token,
        )
        if read_stage_cache("stock_enrichment", cache_key) is None:
            raise RuntimeError(
                f"Stage 3 enrichment for {symbol} was not persisted to Turso."
            )
    if not decisions or not any(
        getattr(decision, "passed", False)
        and getattr(decision, "features", None)
        for decision in decisions
    ):
        return results, errors
    if not results and not errors:
        raise RuntimeError("Stage 3 produced no enrichment results.")
    return results, errors


def _publish_scanner_snapshot(
    decisions: list[Any],
    instruments: list[dict[str, Any]],
    quotes: dict[str, Any],
    enrichment: dict[str, dict[str, Any]],
) -> str:
    if not turso_is_configured():
        return ""
    rows = _stage2_table_rows(
        decisions,
        instruments,
        quotes,
        GatekeeperConfig(),
        include_rejected=True,
    )
    instruments_by_key = {
        str(item.get("instrument_key") or item.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|"): item
        for item in instruments
    }
    decisions_by_key = {
        str(getattr(item, "instrument_key", "")).strip().upper(): item
        for item in decisions
    }
    fundamentals_by_symbol = get_fundamental_snapshots(
        list(
            dict.fromkeys(
                str(item.get("symbol") or item.get("trading_symbol") or "")
                .strip()
                .upper()
                for item in instruments
                if str(item.get("symbol") or item.get("trading_symbol") or "").strip()
            )
        )
    )
    snapshot_rows = []
    for scan_row in rows:
        instrument_key = str(scan_row.get("Instrument_key") or "").strip().upper()
        instrument = instruments_by_key.get(instrument_key)
        if instrument is None:
            continue
        decision = decisions_by_key.get(instrument_key)
        symbol = str(scan_row.get("Ticker") or "").strip().upper()
        exchange = "BSE" if instrument.get("segment") == "BSE_EQ" else "NSE"
        enrichment_payload = enrichment.get(instrument_key)
        derivatives = (
            enrichment_payload.get("derivatives")
            if isinstance(enrichment_payload, dict)
            else None
        )
        is_fno = (
            derivatives.get("is_fno_eligible")
            if isinstance(derivatives, dict)
            and isinstance(derivatives.get("is_fno_eligible"), bool)
            else instrument.get("is_fno")
        )
        snapshot_rows.append(
            {
                "instrument_key": instrument_key,
                "symbol": symbol,
                "exchange": exchange,
                "payload": {
                    "scan": scan_row,
                    "instrument": {**instrument, "is_fno": is_fno},
                    "quote": quotes.get(instrument_key),
                    "fundamentals": fundamentals_by_symbol.get(
                        symbol, fundamentals_by_symbol.get(symbol.removesuffix(".BO"))
                    ),
                    "features": (
                        decision.features
                        if decision is not None
                        and isinstance(decision.features, dict)
                        else None
                    ),
                    "decision": asdict(decision) if decision is not None else None,
                    "enrichment": enrichment_payload,
                    "is_fno": is_fno,
                },
            }
        )
    batch_id = uuid4().hex
    if not publish_equity_scanner_snapshot(batch_id, snapshot_rows, time.time()):
        raise RuntimeError("The complete scanner snapshot was not published to Turso.")
    active = read_equity_scanner_snapshot()
    if not isinstance(active, dict) or active.get("batch_id") != batch_id:
        raise RuntimeError("Turso did not expose the newly published scanner batch.")
    return batch_id


def _run_pipeline() -> None:
    access_token = str(configured_value("UPSTOX_ANALYTICS_TOKEN", "")).strip()
    if not access_token:
        raise RuntimeError(
            "Configure UPSTOX_ANALYTICS_TOKEN as a GitHub secret; the scheduled "
            "quote, history, and enrichment stages require it."
        )

    instruments, snapshot = _load_all_equity_listings()
    print(f"Stage 0: {len(instruments)} NSE/BSE listing(s) ready.")
    fundamental_symbols = list(
        dict.fromkeys(
            str(item.get("symbol") or item.get("trading_symbol") or "")
            .strip()
            .upper()
            for item in instruments
            if str(item.get("symbol") or item.get("trading_symbol") or "").strip()
        )
    )
    fundamentals_count = refresh_fundamentals_for_symbols(fundamental_symbols)
    print(f"Stage 0 fundamentals: {fundamentals_count} symbol(s) available.")

    instrument_keys = [
        str(item.get("instrument_key") or item.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|")
        for item in instruments
    ]
    if any(not key for key in instrument_keys):
        raise RuntimeError("Stage 0 returned a listing without an instrument key.")

    pulse = _stage1(instrument_keys, access_token)
    quotes = pulse["quotes"]
    print(f"Stage 1: persisted quotes for {len(quotes)} listing(s).")

    try:
        history = sync_daily_history_sync(instrument_keys, access_token)
    except HistorySyncError as error:
        print(
            f"History sync warning: {error.completed} listing(s) synced; "
            f"{len(error.failures)} failed: {error}",
            file=sys.stderr,
        )
    else:
        print(
            f"History sync: {history['synced']} synced; "
            f"{history['skipped']} already current."
        )

    decisions = _stage2(
        instruments,
        quotes,
        _nifty_market_regime(snapshot),
    )
    passed = [
        decision
        for decision in decisions
        if decision.passed and decision.features
    ]
    print(
        f"Stage 2: persisted {len(decisions)} technical decision(s); "
        f"{len(passed)} passed."
    )

    results, errors = _stage3(
        decisions,
        instruments,
        quotes,
        access_token,
    )
    print(
        f"Stage 3: persisted enrichment for {len(results)}/{len(passed)} "
        "passing listing(s)."
    )
    batch_id = _publish_scanner_snapshot(decisions, instruments, quotes, results)
    if batch_id:
        print(f"Scanner snapshot: published batch {batch_id}.")
    save_stage0_fno_tags(
        {
            instrument_key: (
                payload["derivatives"].get("is_fno_eligible")
                if isinstance(payload.get("derivatives"), dict)
                and isinstance(
                    payload["derivatives"].get("is_fno_eligible"), bool
                )
                else None
            )
            for instrument_key, payload in results.items()
        }
    )
    if errors:
        counts = Counter(errors.values())
        summary = "; ".join(
            f"{message} ({count})" for message, count in counts.most_common(3)
        )
        raise RuntimeError(
            f"Stage 3 had {len(errors)} listing failure(s): {summary}"
        )


def run_pipeline() -> None:
    _database_preflight()
    if not turso_is_configured():
        _run_pipeline()
        return
    owner = uuid4().hex
    acquired = acquire_pipeline_job(
        "equity_scanner_daily",
        owner,
        time.time(),
        time.time() + 2 * 60 * 60,
    )
    if acquired is not True:
        raise RuntimeError(
            "Another worker already owns the scheduled equity pipeline lease."
        )
    try:
        _run_pipeline()
    except Exception as error:
        finish_pipeline_job(
            "equity_scanner_daily",
            owner,
            finished_at=time.time(),
            error=str(error),
        )
        raise
    finish_pipeline_job(
        "equity_scanner_daily",
        owner,
        finished_at=time.time(),
    )


def main() -> int:
    try:
        run_pipeline()
    except Exception as error:
        print(f"Scheduled equity pipeline failed: {error}", file=sys.stderr)
        return 1
    print("Scheduled equity pipeline completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
