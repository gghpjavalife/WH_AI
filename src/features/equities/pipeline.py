"""Explicit Stage 0-4 pipeline UI for the equity market scanner."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import datetime, time as datetime_time, timezone
import hashlib
from html import escape
import json
import logging
import math
import re
from queue import Empty, Queue
import sqlite3
import time
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

from core.config import configured_value
from services.cloud import turso_is_configured
from services.stage0_bootstrap import (
    STAGE0_DB_PATH,
    get_fundamental_snapshots,
    prioritize_fundamentals,
    read_stage0_cache,
    request_stage0_refresh,
)
from services.stage0_history_sync import (
    HistorySyncError,
    load_cached_history_frames,
    sync_daily_history_sync,
)
from services.stage1_live_pulse import get_stage1_pulse_cached
from services.stage2_feature_gatekeeper import (
    STAGE2_PROGRESS_INTERVAL,
    GatekeeperConfig,
    GatekeeperDecision,
    _positive_indicator_count,
    apply_jev_gatekeeper_rules,
    evaluate_jev_gatekeeper,
    _fundamental_value,
    fundamental_grade_label,
    gate_why_reason,
    jev_gate_failure_reasons,
    map_jev_signal,
    run_stage2_batch,
    score_technical_features,
    select_liquid_universe,
    should_skip_off_market_spread_gate,
)
from services.stage3_lazy_enrichment import (
    get_stage3_enrichment_cached,
    load_cached_stage3_enrichment,
    load_cached_stage3_enrichment_for_listings,
)
from services.stage4_ai_thesis import (
    JevFirewallError,
    build_governed_ai_payload,
    run_batch_ai_thesis_for_passed_stocks,
)
from services.stage_cache import (
    backfill_equity_scanner_feature_data,
    merge_equity_stock_enrichment,
    read_equity_stock_enrichment_records,
    read_equity_scanner_features,
    read_equity_scanner_meta,
    read_equity_scanner_snapshot,
    read_stage_cache,
    write_stage_cache,
)

_PIPELINE_EXECUTOR = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="equity-pipeline"
)
_STAGE1_EXECUTOR = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="equity-live-pulse"
)
_STAGE2_EXECUTOR = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="equity-technical-screen"
)
_HISTORY_EXECUTOR = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="equity-history-sync"
)
_LOGGER = logging.getLogger(__name__)
_STAGE4_EXECUTOR = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="equity-ai-thesis"
)
_VISIBLE_ENRICHMENT_EXECUTOR = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="equity-visible-enrichment"
)
_STAGE3_MAX_CONCURRENCY = 10
_STAGE3_TIER_ORDER = {
    "STRONG_BUY": 0,
    "BUY": 1,
    "WATCH": 2,
    "REJECTED": 3,
}
_IST = ZoneInfo("Asia/Kolkata")

_STAGE_NAMES = (
    "Universe",
    "Live pulse",
    "Technical screen",
    "Enrichment",
    "AI thesis",
)
_STAGE_DESCRIPTIONS = (
    "INPUT: selected NSE/BSE equity listings. "
    "READS: the latest published instrument and macro snapshots from Turso. "
    "The scheduled producer owns catalog and daily-history refreshes.",
    "INPUT: the selected Stage 0 instrument keys. READS: persisted Upstox full-quote "
    "snapshots with last price, OHLCV, VWAP, top-of-book spread, circuit limits, and "
    "circuit status. Scheduled producers own quote refreshes; the UI is read-only.",
    "INPUT: Stage 1 quotes, up to 260 cached daily candles, and cached fundamentals. "
    "PROCESSES LOCALLY (no network): 22 indicators (trend averages, MACD, RSI, "
    "Bollinger, ATR/squeeze, ADX/choppiness, MFI/VPT/relative volume, stochastic, "
    "ROC, and 52-week distance), then Jev price, spread, volume, trend, solvency, "
    "pledge, and history rules. The latest scanner feature batch can hydrate "
    "persisted decisions. Missing inputs remain unavailable, not zero.",
    "INPUT: Stage 2 passes (and all available portfolio listings). READS: persisted "
    "Turso option-chain metrics, analyst consensus, and recent headlines embedded "
    "in the scanner payload. Scheduled producers own Upstox/Yahoo refreshes; missing "
    "data is displayed as unavailable without a live request.",
    "INPUT: every Stage 2-passed stock with its quote, technicals, macro, "
    "fundamentals, Stage 3 context, and a compact comparison of the full Stage 2 "
    "final list. ON CLICK ONLY: generates one governed Gemini thesis for every "
    "Stage 2-passed stock, sequentially; results appear in the table and assessed "
    "stocks sort highest-first. No automatic AI calls.",
)
_STATUS_LABELS = {
    "success": "Ready",
    "failure": "Failed",
    "refresh_required": "Refresh required",
    "idle": "Not loaded",
    "running": "Running",
}
_STAGE2_SIGNAL = {
    "STRONG_BUY": "STRONG BUY",
    "BUY": "BUY",
    "WATCH": "WATCH",
    "HOLD": "HOLD",
    "REJECTED": "REJECTED",
}


@st.cache_data(ttl=300, show_spinner=False)
def _cached_scanner_features(
    batch_id: str,
    universe_key: str,
    instrument_keys: tuple[str, ...],
    refresh_nonce: int = 0,
) -> pd.DataFrame:
    """Cache feature-only pages plus bounded enrichment and metric backfills."""
    records = read_equity_scanner_features(
        batch_id, universe_key, list(instrument_keys)
    )
    records = backfill_equity_scanner_feature_data(records)
    records = merge_equity_stock_enrichment(
        records, read_equity_stock_enrichment_records()
    )
    frame = pd.DataFrame.from_records(records)
    frame.attrs["refresh_nonce"] = refresh_nonce
    return frame


def _scanner_state_store() -> dict[str, Any]:
    state = st.session_state.get("equities_scanner_state")
    if not isinstance(state, dict):
        state = {}
        st.session_state["equities_scanner_state"] = state
    return state


def _embedded_enrichment_map(features: pd.DataFrame) -> dict[str, dict[str, Any]]:
    enrichment_map = {}
    for row in features.to_dict(orient="records"):
        payload = row.get("row_payload")
        enrichment = payload.get("enrichment") if isinstance(payload, dict) else None
        key = str(row.get("instrument_key") or "").strip().upper().replace(":", "|")
        if key and isinstance(enrichment, dict):
            enrichment_map[key] = dict(enrichment)
    return enrichment_map


def _session_scanner_features(
    batch_id: str,
    universe_key: str,
    instrument_keys: tuple[str, ...],
    scanner_meta: dict[str, Any],
    scanner_store: dict[str, Any],
) -> pd.DataFrame:
    stored_features = scanner_store.get("features_df")
    stored_keys = tuple(scanner_store.get("instrument_keys") or ())
    if (
        scanner_store.get("active_batch_id") == batch_id
        and stored_keys == instrument_keys
        and isinstance(stored_features, pd.DataFrame)
    ):
        return stored_features.copy(deep=True)
    refresh_nonce = int(scanner_store.get("refresh_nonce") or 0)
    features = (
        _cached_scanner_features(
            batch_id, universe_key, instrument_keys, refresh_nonce
        )
        if refresh_nonce
        else _cached_scanner_features(batch_id, universe_key, instrument_keys)
    )
    scanner_store.update(
        {
            "active_batch_id": batch_id,
            "published_at_ist": scanner_meta.get("published_at_ist"),
            "features_df": features.copy(deep=True),
            "instrument_keys": instrument_keys,
            "enrichment_map": _embedded_enrichment_map(features),
        }
    )
    return features


@st.cache_data(ttl=300, show_spinner=False)
def load_cached_enrichment_for_keys(
    active_batch_id: str,
    instrument_keys: tuple[str, ...],
    token_fingerprint: str,
) -> dict[str, dict[str, Any]]:
    """Load Stage 3 cache rows for one immutable snapshot and key set."""
    keys = tuple(
        dict.fromkeys(
            str(key).strip().upper().replace(":", "|")
            for key in instrument_keys
            if str(key).strip()
        )
    )
    if not active_batch_id or not keys:
        return {}
    feature_rows = read_equity_scanner_features(
        active_batch_id,
        "ALL_NSE_BSE",
        list(keys),
    )
    listings = []
    for row in feature_rows:
        key = str(row.get("instrument_key") or "").strip().upper().replace(":", "|")
        payload = row.get("row_payload")
        payload = payload if isinstance(payload, dict) else {}
        instrument = payload.get("instrument")
        instrument = instrument if isinstance(instrument, dict) else {}
        symbol = str(
            instrument.get("symbol")
            or instrument.get("trading_symbol")
            or row.get("ticker")
            or ""
        ).strip().upper()
        if not key or not symbol:
            continue
        is_bse = (
            str(instrument.get("segment") or "").upper() == "BSE_EQ"
            or key.startswith("BSE_EQ|")
        )
        if is_bse and not symbol.endswith(".BO"):
            symbol += ".BO"
        listings.append(
            {
                "instrument_key": key,
                "symbol": symbol,
                "exchange": "BSE" if is_bse else "NSE",
            }
        )
    if not listings:
        return {}
    token = _token()
    current_fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
    if current_fingerprint != token_fingerprint:
        raise RuntimeError("Stage 3 cache identity changed while loading.")
    return load_cached_stage3_enrichment_for_listings(
        listings,
        token,
        batch_size=500,
    )


def _scanner_snapshot_from_features(
    features: pd.DataFrame,
    batch_id: str,
    published_at: float | None,
    published_at_ist: str | None = None,
) -> dict[str, Any]:
    rows = []
    for record in features.to_dict(orient="records"):
        payload = record.get("row_payload")
        payload = dict(payload) if isinstance(payload, dict) else {}
        payload_features = payload.get("features")
        payload_return = payload.get("return_1m_pct")
        if payload_return is None and isinstance(payload_features, dict):
            payload_return = payload_features.get("return_1m_pct")
        payload["scanner_fields"] = {
            field: record.get(field)
            for field in (
                "ltp",
                "spread_pct",
                "volume",
                "turnover_20d",
                "adx_14",
                "choppiness_14",
                "piotroski_f",
                "altman_z",
                "promoter_pledge_pct",
                "horizon_tag",
                "is_fno",
                "is_locked",
                "stage2_passed",
                "return_1d_pct",
                "return_1m_pct",
                "return_3m_pct",
            )
        }
        payload["scanner_fields"]["return_1m_pct"] = (
            record.get("return_1m_pct")
            if record.get("return_1m_pct") is not None
            else payload_return
        )
        history_bars = record.get("history_bars")
        payload["scanner_fields"]["history_bars"] = (
            history_bars
            if history_bars is not None
            else payload.get("history_bars")
        )
        rows.append(
            {
                "instrument_key": record.get("instrument_key"),
                "symbol": record.get("ticker"),
                "exchange": record.get("exchange"),
                "payload": payload,
            }
        )
    return {
        "batch_id": batch_id,
        "published_at": published_at,
        "published_at_ist": published_at_ist,
        "row_count": len(rows),
        "rows": rows,
    }


def _token() -> str:
    broker_name = str(st.session_state.get("broker_name") or "")
    value = (
        st.session_state.get("token")
        if broker_name.casefold() == "upstox"
        else configured_value("UPSTOX_ANALYTICS_TOKEN", "")
    )
    return value.strip() if isinstance(value, str) else ""


def _stage4_gemini_api_key() -> str:
    configured = configured_value("GEMINI_API_KEY", "")
    if isinstance(configured, str) and configured.strip():
        return configured.strip()

    direct_keys = (
        st.session_state.get("user_gemini_api_key"),
        st.session_state.get("user_settings_ai_key_gemini"),
        (
            st.session_state.get("llm_provider_settings", {})
            .get("Gemini", {})
            .get("api_key")
            if isinstance(st.session_state.get("llm_provider_settings"), dict)
            else None
        ),
    )
    for value in direct_keys:
        if isinstance(value, str) and value.strip():
            return value.strip()

    configurations = st.session_state.get("settings_ai_provider_configs", [])
    keys = st.session_state.get("settings_ai_provider_config_keys", {})
    if not isinstance(configurations, list) or not isinstance(keys, dict):
        return ""
    active_id = str(st.session_state.get("settings_ai_active_config_id") or "")
    gemini_configs = [
        item
        for item in configurations
        if isinstance(item, dict) and str(item.get("provider", "")).casefold() == "gemini"
    ]
    gemini_configs.sort(
        key=lambda item: str(item.get("id") or "") != active_id
    )
    for item in gemini_configs:
        value = keys.get(str(item.get("id") or ""))
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _symbol_base(symbol: Any) -> str:
    return str(symbol or "").strip().upper().removesuffix(".NS").removesuffix(".BO")


def _nifty_market_regime(snapshot: dict[str, Any] | None) -> dict[str, float | None]:
    macro = snapshot.get("macro") if isinstance(snapshot, dict) else None
    nifty = macro.get("^NSEI") if isinstance(macro, dict) else None
    nifty = nifty if isinstance(nifty, dict) else {}
    values: dict[str, float | None] = {}
    for output_key, input_key in (
        ("nifty_price", "close"),
        ("nifty_dma_200", "dma_200"),
    ):
        try:
            value = float(nifty.get(input_key))
        except (TypeError, ValueError, OverflowError):
            value = None
        values[output_key] = value if value is not None and math.isfinite(value) else None
    return values


def _symbols_for_exchange(master: pd.DataFrame, exchange: str) -> set[str]:
    if not {"Exchange", "Symbol"}.issubset(master.columns):
        return set()
    exchange = exchange.strip().upper()
    exchange_values = master["Exchange"].astype(str).str.strip().str.upper()
    listings = master
    if exchange == "BSE" and "ISIN" in master.columns:
        nse_isins = {
            str(isin).strip().upper()
            for isin in master.loc[
                exchange_values.eq("NSE"), "ISIN"
            ].dropna()
            if str(isin).strip()
        }
        bse_rows = master.loc[exchange_values.eq("BSE")]
        listings = bse_rows.loc[
            ~bse_rows["ISIN"].astype(str).str.upper().isin(nse_isins)
            | bse_rows["ISIN"].isna()
            | bse_rows["ISIN"].astype(str).str.strip().eq("")
        ]
    else:
        listings = master.loc[exchange_values.eq(exchange)]
    return set(listings["Symbol"].dropna().astype(str))


def _selected_instruments(
    symbols: list[str], stage0_universe: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    listings_by_symbol: dict[str, set[str]] = {}
    for instrument in stage0_universe:
        if not isinstance(instrument, dict):
            continue
        raw_symbol = str(
            instrument.get("symbol") or instrument.get("trading_symbol") or ""
        ).strip().upper()
        if raw_symbol:
            exchange = "BSE" if instrument.get("segment") == "BSE_EQ" else "NSE"
            listings_by_symbol.setdefault(_symbol_base(raw_symbol), set()).add(exchange)

    selected_symbols = set()
    for value in symbols:
        ticker = str(value).strip().upper()
        if not ticker:
            continue
        base = _symbol_base(ticker)
        exchanges = listings_by_symbol.get(base, set())
        if ticker.endswith(".BO"):
            selected_symbols.add((base, "BSE"))
        elif "NSE" in exchanges:
            selected_symbols.add((base, "NSE"))
        elif "BSE" in exchanges:
            selected_symbols.add((base, "BSE"))
    candidates = []
    for instrument in stage0_universe:
        if not isinstance(instrument, dict):
            continue
        raw_symbol = str(
            instrument.get("symbol") or instrument.get("trading_symbol") or ""
        ).strip().upper()
        symbol = _symbol_base(raw_symbol)
        exchange = "BSE" if instrument.get("segment") == "BSE_EQ" else "NSE"
        if (symbol, exchange) in selected_symbols:
            candidates.append(instrument)
    selected_keys = set(
        select_liquid_universe(
            candidates,
            max_instruments=len(candidates),
            min_avg_turnover_inr=0,
        )
    )
    return [
        instrument
        for instrument in candidates
        if str(instrument.get("instrument_key") or instrument.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|")
        in selected_keys
    ]


def _has_bse_listing(universe: list[dict[str, Any]]) -> bool:
    return any(
        isinstance(instrument, dict)
        and str(instrument.get("segment") or "").strip().upper() == "BSE_EQ"
        for instrument in universe
    )


def _friendly_error(index: int, error: Exception, symbol: str | None = None) -> str:
    """Translate provider/cache details into actionable scanner messages."""
    if index == 0 and isinstance(error, HistorySyncError):
        return (
            "Daily candles could not be loaded for some selected stocks. Check "
            f"the Upstox connection and retry. {error}"
        )
    messages = {
        0: "Couldn't load the Stage 0 stock universe or daily history. Check "
        "your connection and refresh the universe.",
        1: "Couldn't load live quotes from Upstox. Check the Upstox connection "
        "and try refreshing the live pulse.",
        2: "Couldn't calculate the technical screen from local data. Refresh "
        "Stage 0 history and live quotes, then try again.",
        3: f"Couldn't load stock enrichment for {symbol or 'the selected stock'}. "
        "Check provider availability and try again.",
        4: f"Couldn't generate the AI thesis for {symbol or 'the screened stocks'}. "
        "Check the Gemini configuration and the displayed data requirements.",
    }
    detail = str(error).strip()
    return f"{messages[index]} {detail}" if detail else messages[index]


def _advance_automatic_stages(
    state: dict[str, Any],
    symbols: list[str],
    instruments: list[dict[str, Any]],
    market_regime: dict[str, float | None] | None = None,
    *,
    enrich_rejected: bool = False,
) -> bool:
    """Run Stages 0–3 automatically for a selected universe."""
    if not symbols:
        return False
    state["market_regime"] = market_regime
    state["selected_symbols"] = list(symbols)
    state["stage3_include_rejected"] = enrich_rejected
    if state.get("stage0_result") is None and state.get("stage0_future") is None:
        if state["statuses"][0] != "failure":
            _handle_stage0(state, symbols)
        return False

    _consume_stage0_future(state)
    if state.get("stage0_result") is None:
        return False

    _consume_stage1_future(state)
    if not state.get("stage1_attempted"):
        state["stage1_attempted"] = True
        _handle_stage1(state, instruments, st.session_state)
        if state.get("stage1_result") is not None:
            return True

    _consume_stage2_future(state, instruments)
    _consume_stage2_fundamentals_future(state, instruments)
    _consume_history_future(state)
    if (
        state.get("stage2_history_refresh_pending")
        and not isinstance(state.get("stage2_future"), Future)
    ):
        state["stage2_history_refresh_pending"] = False
        state["stage2_attempted"] = False
        state["stage3_attempted"] = False
        state["stage2_provisional_status"] = None
        state["stage2_provisional_message"] = None
        _set_stage(
            state,
            2,
            "running",
            "Daily history sync finished; refreshing technical results with "
            "the newly cached candles.",
        )
    history_future = state.get("history_future")
    history_sync_pending = isinstance(history_future, Future) and not history_future.done()
    if (
        state.get("stage1_result") is not None
        and not state.get("stage2_attempted")
        and state["statuses"][1] != "failure"
    ):
        state["stage2_attempted"] = True
        _handle_stage2(
            state,
            instruments,
            GatekeeperConfig(**state.get("gatekeeper_config", {})),
            market_regime,
        )
        _consume_stage2_future(state, instruments)

    if isinstance(state.get("stage2_future"), Future):
        return False
    if (
        history_sync_pending
        and state.get("stage2_attempted")
        and state["statuses"][2] != "failure"
    ):
        state["stage2_provisional_status"] = state["statuses"][2]
        state["stage2_provisional_message"] = state["messages"][2]
        _set_stage(state, 2, "running", "")

    if state.get("stage2_attempted"):
        if state["statuses"][2] == "failure":
            _set_stage(
                state,
                3,
                "refresh_required",
                "Stock enrichment is waiting for the technical screen to complete.",
            )
            return False
        _consume_stage3_future(state)
        if state.get("stage3_future") is None and not state.get("stage3_attempted"):
            state["stage3_attempted"] = True
            _set_stage(
                state,
                3,
                "success",
                "Stage 3 external enrichment loads only when requested; cached "
                "Turso rows are read without background polling.",
            )
        _start_stage2_fundamentals_refresh(state, instruments)
    return False


def _stage0_prepare(
    symbols: list[str], *, hydrate_fundamentals: bool = True
) -> dict[str, Any]:
    cache_key = hashlib.sha256(
        json.dumps(
            [symbol.strip().upper() for symbol in symbols],
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    snapshot = read_stage0_cache()
    cached = read_stage_cache("universe", cache_key)
    if (
        cached is not None
        and isinstance(cached["payload"].get("instruments"), list)
        and isinstance(cached["payload"].get("macro"), dict)
        and isinstance(cached["payload"].get("missing_symbols", []), list)
        and (
            not snapshot
            or float(cached["fetched_at"]) >= float(snapshot.get("updated_at", 0))
        )
    ):
        payload = cached["payload"]
        instruments = [
            item for item in payload["instruments"] if isinstance(item, dict)
        ]
        if len(instruments) == len(payload["instruments"]):
            cached_snapshot = {
                "server_epoch": int(payload.get("server_epoch") or cached["fetched_at"]),
                "updated_at": float(cached["fetched_at"]),
                "universe_updated_at": float(cached["fetched_at"]),
                "macro_updated_at": float(cached["fetched_at"]),
                "universe": instruments,
                "macro": payload["macro"],
            }
            return {
                "snapshot": cached_snapshot,
                "instruments": instruments,
                "missing_symbols": payload.get("missing_symbols", []),
            }

    cached_universe = snapshot.get("universe") or [] if isinstance(snapshot, dict) else []
    selected_instruments = _selected_instruments(symbols, cached_universe)
    if not isinstance(snapshot, dict) or not cached_universe:
        if hydrate_fundamentals:
            refresh_future = request_stage0_refresh(force=True)
        else:
            refresh_future = request_stage0_refresh(
                force=True, hydrate_fundamentals=False
            )
        if refresh_future is not None:
            refresh_future.result()
        snapshot = read_stage0_cache()
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("universe"), list):
        raise RuntimeError("Stage 0 instrument and macro data are unavailable.")
    instruments = _selected_instruments(symbols, snapshot.get("universe") or [])
    if symbols and not instruments:
        if all(str(symbol).strip().upper().endswith(".BO") for symbol in symbols):
            raise RuntimeError(
                "The persisted Stage 0 master has no matching BSE listing. "
                "Wait for the scheduled catalog refresh, then retry."
            )
        raise RuntimeError(
            "The selected stocks are not available in the Stage 0 instrument "
            "master. Wait for the scheduled catalog refresh, then retry."
        )
    available_listings = {
        (
            _symbol_base(
                str(
                    instrument.get("symbol")
                    or instrument.get("trading_symbol")
                    or ""
                ).strip().upper()
            ),
            "BSE" if instrument.get("segment") == "BSE_EQ" else "NSE",
        )
        for instrument in snapshot.get("universe") or []
        if isinstance(instrument, dict)
    }
    missing_symbols = [
        symbol
        for symbol in symbols
        if (
            _symbol_base(symbol),
            "BSE" if symbol.strip().upper().endswith(".BO") else "NSE",
        )
        not in available_listings
        and not (
            not symbol.strip().upper().endswith(".BO")
            and (_symbol_base(symbol), "BSE") in available_listings
        )
    ]
    result = {
        "snapshot": snapshot,
        "instruments": instruments,
        "missing_symbols": missing_symbols,
    }
    if not missing_symbols:
        write_stage_cache(
            "universe",
            cache_key,
            {
                "server_epoch": snapshot.get("server_epoch")
                or snapshot.get("updated_at", time.time()),
                "macro": snapshot.get("macro") or {},
                "instruments": instruments,
                "missing_symbols": missing_symbols,
            },
            time.time(),
        )
    return result


def _key_signature(symbols: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(symbols)).encode("utf-8")).hexdigest()[:16]


def _new_pipeline_state(signature: str) -> dict[str, Any]:
    return {
        "signature": signature,
        "statuses": ["idle"] * 5,
        "messages": [""] * 5,
        "stage_updated_at": [None] * 5,
        "stage_timestamp_source": "TURSO",
        "stage0_future": None,
        "stage0_result": None,
        "history_future": None,
        "history_result": None,
        "history_error": None,
        "stage1_future": None,
        "bse_catalog_future": None,
        "bse_catalog_refresh_failed": False,
        "stage1_result": None,
        "stage1_attempted": False,
        "stage2_future": None,
        "stage2_progress_events": None,
        "stage2_progress": {"phase": "", "completed": 0, "total": 0},
        "stage2_fundamentals_future": None,
        "stage2_fundamentals_checked_at": 0.0,
        "stage2_fundamentals_error": None,
        "stage2_fundamentals_loaded": False,
        "stage2_attempted": False,
        "stage2_history_refresh_pending": False,
        "stage2_provisional_status": None,
        "stage2_provisional_message": None,
        "stage2_decisions": {},
        "stage2_feature_records": [],
        "stage2_rows": [],
        "stage2_all_rows": [],
        "stage2_fundamentals": {},
        "stage3_results": {},
        "stage3_errors": {},
        "stage3_future": None,
        "stage3_attempted": False,
        "stage3_progress": {"completed": 0, "total": 0, "current": ""},
        "stage3_progress_events": None,
        "stage4_results": {},
        "stage4_errors": {},
        "stage4_future": None,
        "stage4_auto_signature": None,
        "visible_stage3_future": None,
        "visible_stage3_symbols": set(),
        "visible_stage3_progress_events": None,
        "scanner_snapshot_batch_id": None,
        "scanner_snapshot_config": None,
        "stage4_progress_events": None,
        "stage4_progress": {"completed": 0, "total": 0, "current": ""},
        "selected_symbol": None,
        "gatekeeper_config": {},
    }


def _equity_scanner_poll_interval(now: datetime | None = None) -> str | None:
    """Poll the active scanner snapshot only while NSE/BSE is trading."""
    current = now or datetime.now(_IST)
    if current.tzinfo is None:
        current = current.replace(tzinfo=_IST)
    else:
        current = current.astimezone(_IST)
    if current.weekday() >= 5:
        return None
    market_time = current.time().replace(tzinfo=None)
    return (
        "30s"
        if datetime_time(9, 15) <= market_time <= datetime_time(15, 30)
        else None
    )


def _set_stage(
    state: dict[str, Any], index: int, status: str, message: str = ""
) -> None:
    state["statuses"][index] = status
    state["messages"][index] = message


def _record_stage_db_timestamp(
    state: dict[str, Any], index: int, timestamp: Any
) -> None:
    if not turso_is_configured() or isinstance(timestamp, bool):
        return
    try:
        value = float(timestamp)
    except (TypeError, ValueError, OverflowError):
        return
    if not math.isfinite(value) or value <= 0 or value > time.time():
        return
    updated_at = state.setdefault("stage_updated_at", [None] * 5)
    if isinstance(updated_at, list) and len(updated_at) == len(_STAGE_NAMES):
        updated_at[index] = value


def _consume_stage0_future(state: dict[str, Any]) -> None:
    future = state.get("stage0_future")
    if not isinstance(future, Future) or not future.done():
        return
    try:
        result = future.result()
    except (HistorySyncError, OSError, RuntimeError, sqlite3.Error, TimeoutError, ValueError) as error:
        _set_stage(state, 0, "failure", _friendly_error(0, error))
    else:
        state["stage0_result"] = result
        snapshot = result.get("snapshot")
        if isinstance(snapshot, dict):
            _record_stage_db_timestamp(
                state,
                0,
                snapshot.get("universe_updated_at", snapshot.get("updated_at")),
            )
        missing_symbols = result.get("missing_symbols") or []
        if missing_symbols:
            missing_bse = sum(
                str(symbol).strip().upper().endswith(".BO")
                for symbol in missing_symbols
            )
            detail = (
                f"BSE data not loaded for {missing_bse} selected listing(s). "
                if missing_bse
                else f"Stage 0 data is missing for {len(missing_symbols)} selected stock(s). "
            )
            _set_stage(state, 0, "refresh_required", detail)
        else:
            _set_stage(state, 0, "success", "Stage 0 universe is ready.")
        if result.get("instruments"):
            status = state["statuses"][0]
            message = state["messages"][0]
            if status == "success":
                message = "Universe ready. Connect Upstox to sync daily candles into Turso."
            else:
                message = (
                    f"{message} Connect Upstox to sync daily candles into Turso."
                )
            _set_stage(state, 0, status, message)
        _start_history_sync(state, result.get("instruments") or [])
    state["stage0_future"] = None


def _start_history_sync(
    state: dict[str, Any], instruments: list[dict[str, Any]]
) -> None:
    if state.get("history_future") is not None:
        return
    token = _token()
    keys = [
        str(instrument.get("instrument_key") or instrument.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|")
        for instrument in instruments
        if isinstance(instrument, dict)
    ]
    keys = [key for key in keys if key]
    if not keys or not token:
        return
    state["history_future"] = _HISTORY_EXECUTOR.submit(
        sync_daily_history_sync,
        keys,
        token,
        db_path=STAGE0_DB_PATH,
    )
    message = state["messages"][0]
    if message:
        message = f"{message} Daily history is syncing in the background."
    else:
        message = "Universe ready. Daily history is syncing in the background."
    _set_stage(
        state,
        0,
        state["statuses"][0],
        message,
    )


def _consume_history_future(state: dict[str, Any]) -> None:
    future = state.get("history_future")
    if not isinstance(future, Future) or not future.done():
        return
    try:
        result = future.result()
    except Exception as error:
        _LOGGER.exception("Background daily history sync failed.")
        state["history_error"] = str(error)
        synced_count = int(getattr(error, "completed", 0) or 0)
        _set_stage(
            state,
            0,
            "refresh_required",
            "Universe is ready, but some daily history could not be synced. "
            f"Technical screening will use available cached history. "
            f"{error}",
        )
    else:
        state["history_result"] = result
        synced_count = int(result.get("synced", 0) or 0)
        status = state["statuses"][0]
        message = state["messages"][0]
        if message:
            message = f"{message} "
        _set_stage(
            state,
            0,
            status,
            f"{message}Daily history synced for "
            f"{result.get('synced', 0)} listing(s); "
            f"{result.get('skipped', 0)} fresh listing(s) skipped.",
        )
    state["history_future"] = None
    if state.get("stage2_attempted") and synced_count:
        if isinstance(state.get("stage2_future"), Future):
            state["stage2_history_refresh_pending"] = True
        else:
            state["stage2_attempted"] = False
            state["stage3_attempted"] = False
            state["stage2_provisional_status"] = None
            state["stage2_provisional_message"] = None
            _set_stage(
                state,
                2,
                "running",
                "Daily history sync finished; refreshing technical results with "
                "the newly cached candles.",
            )
    elif state.get("stage2_attempted"):
        provisional_status = state.pop("stage2_provisional_status", None)
        provisional_message = state.pop("stage2_provisional_message", None)
        if isinstance(provisional_status, str):
            _set_stage(
                state,
                2,
                provisional_status,
                provisional_message if isinstance(provisional_message, str) else "",
            )


def _format_feature_value(value: Any) -> str:
    if value is None:
        return "Unavailable"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{number:.2f}" if pd.notna(number) else "Unavailable"


_TECHNICAL_INDICATORS = (
    ("sma_20", "SMA 20", "Current price above average is a positive short-term trend."),
    ("sma_50", "SMA 50", "Current price above average is a positive medium-term trend."),
    ("sma_200", "SMA 200", "Current price above average is a positive long-term trend."),
    ("ema_21", "EMA 21", "Current price above average is a positive recent trend."),
    ("macd_line", "MACD line", "MACD above its signal line indicates positive momentum."),
    ("macd_signal", "MACD signal", "A positive signal-line value supports upward momentum."),
    ("macd_hist", "MACD histogram", "A positive histogram means MACD is above its signal."),
    ("rsi_14", "RSI 14", "50–70 is treated as constructive; above 70 or below 40 as weak/extended."),
    ("bb_upper", "Bollinger upper", "Upper 20-day band; context only, not a directional pass."),
    ("bb_lower", "Bollinger lower", "Price above the lower band indicates it is not below the lower range."),
    ("bb_width_pct", "Bollinger width %", "Band width describes volatility; it is not directional."),
    ("atr_14", "ATR 14", "Average daily price range; risk context, not directional."),
    ("atr_percentile", "ATR percentile", "Relative volatility rank; risk context, not directional."),
    ("squeeze_alert", "Bollinger/Keltner squeeze", "A squeeze flags volatility compression, not direction."),
    ("adx_14", "ADX 14", "ADX at or above the configured trend threshold indicates trend strength."),
    ("choppiness_14", "Choppiness 14", "A lower value indicates a more directional rather than choppy regime."),
    ("mfi_14", "MFI 14", "MFI at or above 50 indicates positive volume-weighted momentum."),
    ("vpt", "Volume-price trend", "Positive cumulative volume-price trend is treated as supportive."),
    ("rvol_20", "Relative volume 20", "At or above 1.0 means volume is at/above its 20-day average."),
    ("stoch_k", "Stochastic %K", "20–80 is treated as a constructive, non-extreme range."),
    ("roc_10", "Rate of change 10", "Positive 10-session rate of change indicates upward momentum."),
    ("dist_52w_high_pct", "Distance from 52-week high %", "Within 10% of the 52-week high indicates relative strength."),
)


def _technical_indicator_checks(
    features: dict[str, Any],
    gatekeeper_config: GatekeeperConfig | None = None,
) -> list[tuple[str, str, str]]:
    config = gatekeeper_config or GatekeeperConfig()
    price = features.get("last_price")
    macd_line = features.get("macd_line")
    macd_signal = features.get("macd_signal")
    checks = []
    for key, label, _description in _TECHNICAL_INDICATORS:
        value = features.get(key)
        if value is None:
            status = "Unavailable"
        elif key in {"sma_20", "sma_50", "sma_200", "ema_21"}:
            status = "Positive" if price is not None and price > value else "Negative"
        elif key == "macd_line":
            status = "Neutral" if macd_signal is None else (
                "Positive" if macd_line > macd_signal else "Negative"
            )
        elif key in {"macd_signal", "macd_hist"}:
            status = "Positive" if value > 0 else "Negative"
        elif key == "rsi_14":
            status = (
                "Positive"
                if 50 <= value <= 70
                else "Negative"
                if value > 70 or value < 40
                else "Neutral"
            )
        elif key == "bb_lower":
            status = "Positive" if price is not None and price >= value else "Negative"
        elif key in {"bb_upper", "bb_width_pct", "atr_14", "atr_percentile", "squeeze_alert"}:
            status = "Neutral"
        elif key == "adx_14":
            status = "Positive" if value >= config.min_adx_trend else "Negative"
        elif key == "choppiness_14":
            status = (
                "Positive"
                if value <= config.max_choppiness_index
                else "Negative"
            )
        elif key == "mfi_14":
            status = "Positive" if value >= 50 else "Negative"
        elif key in {"vpt", "roc_10"}:
            status = "Positive" if value > 0 else "Negative"
        elif key == "rvol_20":
            status = "Positive" if value >= 1 else "Negative"
        elif key == "stoch_k":
            status = "Positive" if 20 <= value <= 80 else "Neutral"
        elif key == "dist_52w_high_pct":
            status = "Positive" if value >= -10 else "Negative"
        else:
            status = "Neutral"
        checks.append((label, _format_feature_value(value), status))
    return checks


def _technical_indicator_table(
    features: dict[str, Any],
    gatekeeper_config: GatekeeperConfig | None = None,
) -> list[dict[str, str]]:
    checks = _technical_indicator_checks(features, gatekeeper_config)
    return [
        {
            "Indicator": label,
            "Value": value,
            "Read": status,
            "What it means": description,
        }
        for (key, label, description), (_, value, status) in zip(
            _TECHNICAL_INDICATORS, checks
        )
    ]


def _stage2_table_rows(
    decisions: list[GatekeeperDecision],
    instruments: list[dict[str, Any]],
    quotes: dict[str, Any],
    gatekeeper_config: GatekeeperConfig | None = None,
    *,
    include_rejected: bool = False,
) -> list[dict[str, Any]]:
    by_key = {
        str(instrument.get("instrument_key") or instrument.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|"): instrument
        for instrument in instruments
    }
    rows = []
    for decision in decisions:
        if not include_rejected and not decision.passed:
            continue
        instrument = by_key.get(decision.instrument_key, {})
        symbol = str(
            instrument.get("symbol")
            or instrument.get("trading_symbol")
            or decision.symbol
        ).strip().upper()
        if instrument.get("segment") == "BSE_EQ" and not symbol.endswith(".BO"):
            symbol += ".BO"
        features = decision.features or {}
        classification = decision.investment_classification or {}
        quote = quotes.get(decision.instrument_key) or {}
        config = gatekeeper_config or GatekeeperConfig()
        previous_close = quote.get("close")
        current_price = features.get("last_price") or quote.get("last_price")
        daily_change = features.get("return_1d_pct")
        try:
            quote_change = quote.get("change_pct")
            if quote_change is not None and float(quote_change) != 0:
                daily_change = float(quote_change)
            elif daily_change is None and previous_close and current_price:
                daily_change = (float(current_price) / float(previous_close) - 1) * 100
        except (TypeError, ValueError, ZeroDivisionError):
            pass
        indicator_values = {
            "Price": current_price,
            "Daily_change_%": daily_change,
            "SMA_20": features.get("sma_20"),
            "SMA_50": features.get("sma_50"),
            "SMA_200": features.get("sma_200"),
            "EMA_21": features.get("ema_21"),
            "MACD": features.get("macd_line"),
            "MACD_signal": features.get("macd_signal"),
            "MACD_histogram": features.get("macd_hist"),
            "RSI_14": features.get("rsi_14"),
            "ATR_14": features.get("atr_14"),
            "ATR_%": features.get("atr_percentile"),
            "ADX_14": features.get("adx_14"),
            "CCI_20": None,
            "MFI_14": features.get("mfi_14"),
            "Bollinger_lower": features.get("bb_lower"),
            "Bollinger_upper": features.get("bb_upper"),
            "Bollinger_width_%": features.get("bb_width_pct"),
            "Stochastic_%K": features.get("stoch_k"),
            "Volatility_20d_annualized_%": None,
            "Return_1m_%": features.get("return_1m_pct"),
            "Return_3m_%": features.get("return_3m_pct"),
            "Average_volume_20d": None,
            "Volume_vs_average": features.get("rvol_20"),
            "52w_high": None,
            "52w_low": None,
            "52w_range_position_%": None,
            "As_of": quote.get("timestamp"),
        }
        checks = _technical_indicator_checks(features, gatekeeper_config)
        positive_checks = _positive_indicator_count(features)
        horizon_tag = str(
            classification.get("investment_tag") or decision.investment_tag or "REJECT"
        )
        recommendation = map_jev_signal(
            positive_checks,
            features.get("rvol_20"),
            horizon_tag,
            decision.passed,
        )
        investment_tag = horizon_tag
        fundamental_f = classification.get("piotroski_f")
        fundamental_z = classification.get("altman_z")
        grade_label = getattr(decision, "fund_grade_label", "—")
        if grade_label == "—":
            grade_label = fundamental_grade_label(fundamental_f, fundamental_z)
        gate_row = {
            "ltp": current_price,
            "spread_pct": quote.get("bid_ask_spread_pct"),
            "volume": quote.get("volume"),
            "adx_14": features.get("adx_14"),
            "choppiness_14": features.get("choppiness_14"),
            "piotroski_f": fundamental_f,
            "altman_z": fundamental_z,
            "promoter_pledge_pct": classification.get("promoter_pledge_pct"),
            "history_bars": features.get("history_bars", config.min_history_bars),
            "is_locked": quote.get("is_circuit_locked"),
            "positive_checks": positive_checks,
            "rel_volume": features.get("rvol_20"),
            "horizon_tag": horizon_tag,
            "return_1d_pct": features.get("return_1d_pct"),
            "return_1m_pct": features.get("return_1m_pct"),
            "return_3m_pct": features.get("return_3m_pct"),
        }
        gate_reason = getattr(decision, "gate_why_reason", "—")
        if gate_reason == "—":
            gate_reason = gate_why_reason(
                gate_row, config, recommendation, decision.passed
            )
        if recommendation == "REJECTED":
            rejection_details = []
            gate_reasons = [
                item
                for item in decision.reject_reasons
                if item != "HORIZON_REJECT" and not item.startswith("POSITIVE_CHECKS<")
            ]
            if gate_reasons:
                rejection_details.append(
                    "Jev rules failed: " + "; ".join(gate_reasons)
                )
            if horizon_tag.strip().upper() == "REJECT":
                failed_horizon_checks = list(
                    dict.fromkeys(
                        list(getattr(decision, "failed_short", []) or [])
                        + list(getattr(decision, "failed_long", []) or [])
                    )
                )
                rejection_details.append(
                    "Horizon REJECT: failed fundamental checks: "
                    + ", ".join(failed_horizon_checks)
                    if failed_horizon_checks
                    else "Horizon REJECT: fundamental checks did not meet either investment horizon."
                )
            if positive_checks < 8:
                rejection_details.append(
                    f"Positive checks {positive_checks}/22 below the minimum of 8."
                )
            reason = "; ".join(rejection_details) or (
                "Rejected: Stage 2 data is unavailable."
            )
        elif (
            recommendation == "BUY"
            and positive_checks >= 14
            and horizon_tag.strip().upper() == "SHORT + LONG"
        ):
            relative_volume = features.get("rvol_20")
            try:
                relative_volume = float(relative_volume)
            except (TypeError, ValueError, OverflowError):
                relative_volume = None
            shown_volume = (
                "unavailable"
                if relative_volume is None or not math.isfinite(relative_volume)
                else f"{relative_volume:.2f}x"
            )
            reason = (
                f"Downgraded to BUY: relative volume {shown_volume} is below "
                "1.20x for STRONG BUY."
            )
        elif positive_checks >= 12:
            reason = f"Signal based on {positive_checks} of 22 positive checks."
        else:
            reason = "Hold: 8–11 of 22 technical checks are positive."
        rows.append(
            {
                "Ticker": symbol,
                "Instrument_key": decision.instrument_key,
                "Exchange": str(
                    instrument.get("exchange")
                    or (
                        "BSE"
                        if str(instrument.get("segment") or "").upper() == "BSE_EQ"
                        or decision.instrument_key.upper().startswith("BSE_EQ|")
                        else "NSE"
                    )
                ).upper(),
                "Is_FNO": instrument.get("is_fno") is True
                or instrument.get("is_fno") == 1
                or str(instrument.get("is_fno") or "").strip().lower() in {"1", "true", "yes"},
                **indicator_values,
                "Recommendation": recommendation,
                "Investment_tag": investment_tag,
                "Fund_grade": grade_label,
                "Gate_why": gate_reason,
                "Piotroski_F": fundamental_f,
                "Altman_Z": fundamental_z,
                "Pass_short": bool(classification.get("pass_short")),
                "Pass_long": bool(classification.get("pass_long")),
                "Investment_partial_data_warning": bool(
                    classification.get("partial_data_warning")
                ),
                "Market_regime_warning": bool(
                    classification.get("market_regime_warning")
                ),
                "Signal_score": decision.score,
                "Positive_signals": positive_checks,
                "Total_signals": 22,
                "Indicator_checks": checks,
                "Indicator_signals": "",
                "Reason": reason,
                "Passes_filters": decision.passed and recommendation != "REJECTED",
            }
        )
    return rows


def _scanner_snapshot_table_rows(
    snapshot: dict[str, Any],
    instruments: list[dict[str, Any]],
    config: GatekeeperConfig,
    market_regime: dict[str, float | None] | None,
) -> tuple[
    list[dict[str, Any]],
    dict[str, GatekeeperDecision],
    dict[str, Any],
    dict[str, Any],
    list[dict[str, Any]],
]:
    instrument_by_key = {
        str(item.get("instrument_key") or item.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|"): item
        for item in instruments
    }
    quotes: dict[str, Any] = {}
    decisions: dict[str, GatekeeperDecision] = {}
    enrichment: dict[str, Any] = {}
    feature_records = []
    for record in snapshot.get("rows", []):
        if not isinstance(record, dict):
            continue
        key = str(record.get("instrument_key") or "").strip().upper()
        payload = record.get("payload")
        if not key or not isinstance(payload, dict):
            continue
        instrument = instrument_by_key.get(key)
        if instrument is None:
            instrument = payload.get("instrument")
            if not isinstance(instrument, dict):
                continue
            instrument_by_key[key] = instrument
        quote = payload.get("quote")
        if isinstance(quote, dict):
            quotes[key] = quote
        features = payload.get("features")
        fundamentals = payload.get("fundamentals")
        symbol = str(
            instrument.get("symbol")
            or instrument.get("trading_symbol")
            or record.get("symbol")
            or ""
        ).strip().upper()
        if instrument.get("segment") == "BSE_EQ" and not symbol.endswith(".BO"):
            symbol += ".BO"
        cached_decision = payload.get("decision")
        cached_enrichment = payload.get("enrichment")
        if not isinstance(cached_enrichment, dict):
            cached_enrichment = payload.get("stage3_enrichment")
        if isinstance(cached_enrichment, dict):
            enrichment[key] = cached_enrichment
        decision = None
        if isinstance(cached_decision, dict):
            classification = cached_decision.get("investment_classification")
            classification = classification if isinstance(classification, dict) else {}
            decision_fields = {
                name: cached_decision[name]
                for name in GatekeeperDecision.__dataclass_fields__
                if name in cached_decision
            }
            decision_fields.update(
                instrument_key=key,
                symbol=symbol,
                features=features if isinstance(features, dict) else {},
                investment_classification=classification,
                partial_data_warning=bool(
                    cached_decision.get(
                        "partial_data_warning",
                        classification.get("partial_data_warning", False),
                    )
                ),
                investment_tag=str(
                    cached_decision.get(
                        "investment_tag",
                        classification.get("investment_tag", "REJECT"),
                    )
                ),
                is_lender=bool(
                    cached_decision.get(
                        "is_lender", classification.get("is_lender", False)
                    )
                ),
                market_regime_warning=bool(
                    cached_decision.get(
                        "market_regime_warning",
                        classification.get("market_regime_warning", False),
                    )
                ),
            )
            try:
                decision = GatekeeperDecision(**decision_fields)
            except (TypeError, ValueError):
                decision = None
        if decision is None:
            decision = evaluate_jev_gatekeeper(
                key,
                symbol,
                quote if isinstance(quote, dict) else None,
                features if isinstance(features, dict) else None,
                fundamentals if isinstance(fundamentals, dict) else None,
                config,
                market_regime,
            )
        decisions[key] = decision
        scanner_fields = (
            payload.get("scanner_fields")
            if isinstance(payload.get("scanner_fields"), dict)
            else {}
        )
        if isinstance(features, dict):
            backfilled_returns = {
                name: scanner_fields[name]
                for name in (
                    "return_1d_pct",
                    "return_1m_pct",
                    "return_3m_pct",
                )
                if features.get(name) is None
                and scanner_fields.get(name) is not None
            }
            if backfilled_returns:
                features = {**features, **backfilled_returns}
            fundamentals = payload.get("fundamentals")
            fundamentals = (
                fundamentals if isinstance(fundamentals, dict) else {}
            )
            fundamentals = dict(fundamentals)
            for name in ("piotroski_f_score", "altman_z_score"):
                field = "piotroski_f" if name == "piotroski_f_score" else "altman_z"
                if fundamentals.get(name) is None and scanner_fields.get(field) is not None:
                    fundamentals[name] = scanner_fields[field]
            payload["features"] = features
            payload["fundamentals"] = fundamentals
            decision.features = features
        feature_records.append(
            {
                "instrument_key": key,
                "symbol": symbol,
                "features": features if isinstance(features, dict) else None,
                "quote": quote if isinstance(quote, dict) else None,
                "fundamentals": (
                    fundamentals if isinstance(fundamentals, dict) else {}
                ),
                "decision": decision,
                **scanner_fields,
            }
        )
    decisions = {
        decision.instrument_key: decision
        for decision in _apply_cached_jev_rules(
            feature_records,
            config,
            market_regime,
            snapshot.get("published_at_ist") or snapshot.get("published_at"),
        )
    }
    ordered_decisions = sorted(
        decisions.values(), key=lambda decision: (-decision.score, decision.instrument_key)
    )
    rows = _stage2_table_rows(
        ordered_decisions,
        list(instrument_by_key.values()),
        quotes,
        config,
        include_rejected=True,
    )
    return rows, decisions, quotes, enrichment, feature_records


def _hydrate_scanner_snapshot(
    state: dict[str, Any],
    snapshot: dict[str, Any],
    instruments: list[dict[str, Any]],
    stage0_snapshot: dict[str, Any] | None,
    selected_symbols: list[str],
) -> None:
    config = GatekeeperConfig(**state.get("gatekeeper_config", {}))
    cache_signature = (snapshot.get("batch_id"), asdict(config))
    if state.get("scanner_snapshot_config") == cache_signature:
        return
    market_regime = _nifty_market_regime(stage0_snapshot)
    state["scanner_published_at_ist"] = (
        snapshot.get("published_at_ist") or snapshot.get("published_at")
    )
    if selected_symbols:
        selected_keys = {
            str(item.get("instrument_key") or item.get("key") or "")
            .strip()
            .upper()
            .replace(":", "|")
            for item in instruments
        }
        selected_keys.discard("")
        snapshot = {
            **snapshot,
            "rows": [
                record
                for record in snapshot.get("rows", [])
                if isinstance(record, dict)
                and str(record.get("instrument_key") or "")
                .strip()
                .upper()
                .replace(":", "|")
                in selected_keys
            ],
        }
    rows, decisions, quotes, _snapshot_enrichment, feature_records = _scanner_snapshot_table_rows(
        snapshot, instruments, config, market_regime
    )
    selected_bases = {_symbol_base(symbol) for symbol in selected_symbols}
    if selected_bases:
        rows = [row for row in rows if _symbol_base(row.get("Ticker")) in selected_bases]
        decisions = {
            key: decision
            for key, decision in decisions.items()
            if _symbol_base(decision.symbol) in selected_bases
        }
        selected_keys = set(decisions)
        quotes = {key: value for key, value in quotes.items() if key in selected_keys}
        feature_records = [
            record
            for record in feature_records
            if record["instrument_key"] in selected_keys
        ]
    state["scanner_snapshot_batch_id"] = snapshot.get("batch_id")
    state["scanner_snapshot_config"] = cache_signature
    state["stage1_result"] = {
        "quotes": quotes,
        "fetched_at": snapshot.get("published_at"),
        "cache_source": "TURSO_SCANNER_SNAPSHOT",
    }
    state["stage1_attempted"] = True
    state["stage2_decisions"] = decisions
    state["stage2_feature_records"] = feature_records
    state["stage2_rows"] = [
        row for row in rows if row.get("Passes_filters")
    ]
    state["stage2_all_rows"] = rows
    state["stage2_attempted"] = True
    state["stage2_fundamentals_loaded"] = True
    state["stage2_fundamentals"] = {
        record["symbol"]: record.get("fundamentals", {})
        for record in feature_records
        if isinstance(record.get("symbol"), str)
        and isinstance(record.get("fundamentals"), dict)
    }
    passed_keys = {
        key
        for key, decision in decisions.items()
        if decision.passed and decision.features
    }
    state["stage3_results"] = _snapshot_enrichment
    state["stage3_attempted"] = True
    state["market_regime"] = market_regime
    state["selected_symbols"] = list(selected_symbols)
    state["statuses"][0:3] = ["success", "success", "success"]
    state["messages"][0:3] = [
        "Loaded the current producer snapshot from Turso.",
        "Live quotes loaded from the producer snapshot.",
        "Jev decisions recalculated locally from cached Stage 2 features.",
    ]
    enriched_passed = sum(key in _snapshot_enrichment for key in passed_keys)
    state["statuses"][3] = (
        "success" if enriched_passed >= len(passed_keys) else "refresh_required"
    )
    state["messages"][3] = (
        f"Stage 3 enrichment is available in Turso for {enriched_passed} of "
        f"{len(passed_keys)} passed stocks."
    )
    enrichment_timestamps = []
    for result in _snapshot_enrichment.values():
        if not isinstance(result, dict):
            continue
        try:
            timestamp = float(result.get("fetched_at") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if timestamp > 0 and math.isfinite(timestamp):
            enrichment_timestamps.append(timestamp)
    if enrichment_timestamps:
        _record_stage_db_timestamp(state, 3, max(enrichment_timestamps))
    _record_stage_db_timestamp(state, 1, snapshot.get("published_at"))
    _record_stage_db_timestamp(state, 2, snapshot.get("published_at"))


def _visible_stage2_rows(
    state: dict[str, Any], selected_universe: str
) -> list[dict[str, Any]]:
    source_key = (
        "stage2_all_rows"
        if selected_universe in {"Pick individual stocks", "Portfolio holdings"}
        else "stage2_rows"
    )
    rows = state.get(source_key)
    if not isinstance(rows, list) and source_key == "stage2_all_rows":
        rows = state.get("stage2_rows")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _final_filtered_dataframe(
    table_key: str,
    passed_df: pd.DataFrame,
) -> pd.DataFrame:
    """Apply the browser table's latest quick/column filters to passed rows."""
    if passed_df.empty or "Instrument_key" not in passed_df:
        return passed_df.iloc[0:0].copy()
    component_state = st.session_state.get(table_key)
    raw_keys = (
        component_state.get("filtered_rows")
        if isinstance(component_state, dict)
        else None
    )
    if raw_keys is None:
        return passed_df.copy()
    if isinstance(raw_keys, str):
        try:
            raw_keys = json.loads(raw_keys)
        except json.JSONDecodeError:
            return passed_df.iloc[0:0].copy()
    if not isinstance(raw_keys, list):
        return passed_df.iloc[0:0].copy()
    selected_keys = {
        str(key).strip().upper().replace(":", "|")
        for key in raw_keys
        if isinstance(key, str) and key.strip()
    }
    normalized_keys = passed_df["Instrument_key"].map(
        lambda value: str(value if value is not None else "")
        .strip()
        .upper()
        .replace(":", "|")
    )
    return passed_df.loc[normalized_keys.isin(selected_keys)].copy()


def _visible_stage3_instrument_keys(
    table_key: str,
    filtered_df: pd.DataFrame,
    page_size: int = 500,
) -> tuple[str, ...]:
    """Return the browser's visible page keys, bounded by its 500-row maximum."""
    component_state = st.session_state.get(table_key)
    raw_keys = (
        component_state.get("visible_instrument_keys")
        if isinstance(component_state, dict)
        else None
    )
    if isinstance(raw_keys, str):
        try:
            raw_keys = json.loads(raw_keys)
        except json.JSONDecodeError:
            raw_keys = []
    if not isinstance(raw_keys, list):
        return ()
    available = {
        str(key).strip().upper().replace(":", "|")
        for key in filtered_df.get("Instrument_key", pd.Series(dtype=str))
        if str(key).strip()
    }
    return tuple(
        dict.fromkeys(
            normalized
            for key in raw_keys
            if isinstance(key, str)
            and key.strip()
            and (normalized := key.strip().upper().replace(":", "|")) in available
        )
    )[: max(0, page_size)]


def _hydrate_stage3_cache_for_keys(
    state: dict[str, Any],
    instrument_keys: set[str],
) -> None:
    batch_id = str(state.get("scanner_snapshot_batch_id") or "").strip()
    if not batch_id or not instrument_keys:
        return
    results = state.setdefault("stage3_results", {})
    missing_keys = tuple(
        sorted(
            key
            for key in instrument_keys
            if key not in results
        )
    )
    if not missing_keys:
        return
    token_fingerprint = hashlib.sha256(_token().encode("utf-8")).hexdigest()
    cached = load_cached_enrichment_for_keys(
        batch_id,
        missing_keys,
        token_fingerprint,
    )
    results.update(cached)
    for result in cached.values():
        if isinstance(result, dict):
            _record_stage_db_timestamp(state, 3, result.get("fetched_at"))


def _portfolio_fallback_rows(
    symbols: list[str],
    instruments: list[dict[str, Any]],
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    def listing_key(ticker: Any) -> str:
        normalized = str(ticker or "").strip().upper()
        return (
            f"{_symbol_base(normalized)}.BO"
            if normalized.endswith(".BO")
            else _symbol_base(normalized)
        )

    represented_keys = {
        str(row.get("Instrument_key") or "").strip().upper().replace(":", "|")
        for row in rows
        if row.get("Instrument_key")
    }
    represented_listings = {
        listing_key(row.get("Ticker"))
        for row in rows
        if row.get("Ticker")
    }
    fallback_rows = []
    for ticker in symbols:
        selected = _selected_instruments([ticker], instruments)
        instrument = selected[0] if selected else {}
        key = str(
            instrument.get("instrument_key") or instrument.get("key") or ""
        ).strip().upper().replace(":", "|")
        if key and key in represented_keys:
            continue
        if not key and listing_key(ticker) in represented_listings:
            continue
        symbol = str(
            instrument.get("symbol")
            or instrument.get("trading_symbol")
            or ticker
        ).strip().upper()
        if instrument.get("segment") == "BSE_EQ" and not symbol.endswith(".BO"):
            symbol += ".BO"
        has_listing = bool(key)
        fallback_rows.append(
            {
                "Ticker": symbol,
                "Instrument_key": key,
                "Recommendation": "REJECTED" if not has_listing else "NOT RATED",
                "Investment_tag": "REJECT",
                "Pass_short": False,
                "Pass_long": False,
                "Investment_partial_data_warning": True,
                "Market_regime_warning": False,
                "Signal_score": 0,
                "Positive_signals": 0,
                "Total_signals": 0,
                "Indicator_checks": [],
                "Indicator_signals": "",
                "Reason": (
                    (
                        "Rejected: no matching exchange listing is available for "
                        "technical screening or stock enrichment; "
                        "this portfolio holding is retained in the table."
                    )
                    if not has_listing
                    else (
                        "Technical screening returned no decision for this listing; "
                        "it is retained in the table."
                    )
                ),
                "Passes_filters": False,
            }
        )
    return fallback_rows


def _detail_scalar(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        return f"{value:,.4g}"
    if isinstance(value, str):
        clean = value.strip()
        return clean[:600] if clean else None
    return None


def _flatten_detail_values(
    data: dict[str, Any],
    *,
    limit: int = 100,
) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []

    def visit(value: Any, prefix: str, depth: int) -> None:
        if len(rows) >= limit or value is None:
            return
        if isinstance(value, dict) and depth < 2:
            for name, nested in value.items():
                visit(nested, f"{prefix} · {name}" if prefix else str(name), depth + 1)
                if len(rows) >= limit:
                    return
        elif isinstance(value, list):
            return
        else:
            rendered = _detail_scalar(value)
            if rendered is not None:
                label = re.sub(
                    r"(?<=[a-z0-9])(?=[A-Z])",
                    " ",
                    prefix.replace("_", " "),
                )
                rows.append((label.strip().title(), rendered))

    for key, value in data.items():
        visit(value, str(key), 0)
        if len(rows) >= limit:
            break
    return rows


def _flatten_fundamental_fields(
    data: dict[str, Any],
) -> dict[str, int | float | str | bool]:
    fields: dict[str, int | float | str | bool] = {}

    def visit(value: Any, path: tuple[str, ...], depth: int) -> None:
        if len(fields) >= 100 or value is None:
            return
        if isinstance(value, dict) and depth < 3:
            for name, nested in value.items():
                visit(nested, (*path, str(name)), depth + 1)
                if len(fields) >= 100:
                    return
        elif isinstance(value, (str, bool, int, float)):
            if isinstance(value, str) and len(value.strip()) > 120:
                return
            if isinstance(value, float) and not math.isfinite(value):
                return
            label = "Fundamentals · " + " · ".join(path)
            fields[label] = value

    visit(data, (), 0)
    return fields


def _pipeline_details_for_rows(
    rows: list[dict[str, Any]],
    state: dict[str, Any],
    instruments: list[dict[str, Any]],
    macro: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    instruments_by_key = {
        str(instrument.get("instrument_key") or instrument.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|"): instrument
        for instrument in instruments
    }
    stage1 = state.get("stage1_result")
    quotes = stage1.get("quotes", {}) if isinstance(stage1, dict) else {}
    quotes = quotes if isinstance(quotes, dict) else {}
    fundamentals_by_symbol = state.get("stage2_fundamentals", {})
    decisions = state.get("stage2_decisions", {})
    enrichments = state.get("stage3_results", {})
    theses = state.get("stage4_results", {})
    gatekeeper_config = GatekeeperConfig(**state.get("gatekeeper_config", {}))
    result_rows = []

    for original in rows:
        row = dict(original)
        key = str(row.get("Instrument_key") or "").upper().replace(":", "|")
        instrument = instruments_by_key.get(key, {})
        decision = decisions.get(key) if isinstance(decisions, dict) else None
        quote = quotes.get(key, {})
        quote = quote if isinstance(quote, dict) else {}
        feature_data = (decision.features or {}) if decision else {}
        symbol = str(row.get("Ticker") or "")
        fundamentals = {}
        if isinstance(fundamentals_by_symbol, dict):
            fundamentals = fundamentals_by_symbol.get(symbol.strip().upper())
            if not isinstance(fundamentals, dict):
                fundamentals = fundamentals_by_symbol.get(_symbol_base(symbol), {})
        fundamentals = fundamentals if isinstance(fundamentals, dict) else {}
        enrichment = enrichments.get(key, {}) if isinstance(enrichments, dict) else {}
        enrichment = enrichment if isinstance(enrichment, dict) else {}
        derivatives = enrichment.get("derivatives")
        derivatives = dict(derivatives) if isinstance(derivatives, dict) else {}
        news = enrichment.get("news_and_consensus")
        news = dict(news) if isinstance(news, dict) else {}
        is_fno = instrument.get("is_fno")
        if not isinstance(enrichment.get("derivatives"), dict):
            derivatives.setdefault(
                "status",
                "NOT_FNO" if is_fno is False else "Not enriched in DB yet.",
            )
        if not isinstance(enrichment.get("news_and_consensus"), dict):
            news.setdefault("status", "Not enriched in DB yet.")
        thesis_result = theses.get(key, {}) if isinstance(theses, dict) else {}
        thesis = (
            thesis_result.get("thesis")
            if isinstance(thesis_result, dict)
            else None
        )
        confidence = (
            thesis.get("confidence_score")
            if isinstance(thesis, dict)
            else None
        )
        try:
            row["AI_confidence"] = (
                round(float(confidence) * 100, 1)
                if confidence is not None
                else None
            )
        except (TypeError, ValueError, OverflowError):
            row["AI_confidence"] = None
        indicators: dict[str, list[str]] = {}
        groups: list[list[Any]] = []
        sections: list[dict[str, Any]] = []
        context_info: dict[str, str] = {}
        group_index = 0

        def add_group(
            title: str,
            values: list[tuple[str, Any, str, str | None]],
        ) -> None:
            nonlocal group_index
            items = []
            for value_index, (label, value, tone, explanation) in enumerate(values):
                rendered = _detail_scalar(value)
                if rendered is None:
                    continue
                field_key = f"pipeline_{group_index}_{value_index}"
                indicators[field_key] = [rendered, tone]
                items.append([field_key, label])
                if explanation:
                    context_info[field_key] = explanation
            if items:
                groups.append([title, items])
                group_index += 1

        add_group(
            "Company and listing",
            [
                ("Company", instrument.get("name") or instrument.get("company_name") or symbol, "neu", None),
                ("Ticker", symbol, "neu", None),
                ("Exchange", "BSE" if instrument.get("segment") == "BSE_EQ" else "NSE", "neu", None),
                ("ISIN", instrument.get("isin"), "neu", None),
                ("Instrument key", key, "neu", None),
            ],
        )
        quote_labels = (
            ("last_price", "Last traded price"),
            ("open", "Open"),
            ("high", "Day high"),
            ("low", "Day low"),
            ("close", "Previous close"),
            ("volume", "Traded volume"),
            ("vwap", "VWAP"),
            ("bid_ask_spread_pct", "Bid/ask spread %"),
            ("is_circuit_locked", "Circuit locked"),
            ("lower_circuit_limit", "Lower circuit limit"),
            ("upper_circuit_limit", "Upper circuit limit"),
            ("timestamp", "Quote time"),
        )
        quote_values = [
            (label, quote.get(field), "neu", None)
            for field, label in quote_labels
        ]
        if not any(value is not None for _label, value, _tone, _help in quote_values):
            quote_values = [("Status", "Quote not available", "missing", None)]
        add_group("Live quote", quote_values)

        feature_checks = _technical_indicator_checks(
            feature_data, gatekeeper_config
        )
        feature_by_key = {
            key: feature_data.get(key)
            for key, _label, _description in _TECHNICAL_INDICATORS
        }
        feature_status = {
            _TECHNICAL_INDICATORS[index][0]: check[2]
            for index, check in enumerate(feature_checks)
        }
        indicator_items = []
        for field, label, explanation in _TECHNICAL_INDICATORS:
            value = feature_by_key[field]
            if value is None:
                value = "Unavailable"
                tone = "missing"
            else:
                tone = {
                    "Positive": "pos",
                    "Negative": "neg",
                    "Neutral": "neu",
                }.get(feature_status[field], "neu")
            indicator_items.append((label, value, tone, explanation))
        add_group("Technical indicators", indicator_items)

        rule_labels = (
            ("enable_min_last_price", "Minimum price", "min_last_price", "₹"),
            ("enable_max_spread_pct", "Maximum bid/ask spread", "max_spread_pct", "%"),
            ("enable_min_daily_volume", "Minimum daily volume", "min_daily_volume", " shares"),
            ("enable_min_adx_trend", "Minimum ADX", "min_adx_trend", ""),
            ("enable_max_choppiness_index", "Maximum choppiness", "max_choppiness_index", ""),
            ("enable_min_piotroski_score", "Minimum Piotroski score", "min_piotroski_score", ""),
            ("enable_min_altman_z_score", "Minimum Altman Z-score", "min_altman_z_score", ""),
            ("enable_max_promoter_pledge_pct", "Maximum promoter pledge", "max_promoter_pledge_pct", "%"),
        )
        jev_values = [
            (
                "Decision",
                f"{decision.signal_tier} · {decision.score:.1f}/100"
                if decision
                else "Not available",
                "pos" if decision and decision.passed else "neg" if decision else "neu",
                None,
            )
        ]
        for enabled_field, label, value_field, suffix in rule_labels:
            enabled = getattr(gatekeeper_config, enabled_field)
            threshold = getattr(gatekeeper_config, value_field)
            jev_values.append(
                (
                    label,
                    f"{'On' if enabled else 'Off'} · {threshold}{suffix}",
                    "neu",
                    "Configured deterministic gatekeeper threshold.",
                )
            )
        jev_values.append(
            (
                "Rejection reasons",
                "; ".join(decision.reject_reasons)
                if decision and decision.reject_reasons
                else (
                    row.get("Reason")
                    if not decision and row.get("Reason")
                    else "None"
                ),
                "neg" if decision and decision.reject_reasons else "pos",
                None,
            )
        )
        add_group("Jev screening", jev_values)

        classification = (
            decision.investment_classification
            if decision and isinstance(decision.investment_classification, dict)
            else {}
        )
        investment_values = [
            ("Automatic investment tag", classification.get("investment_tag", "REJECT"), "neu", None),
            ("Short-term gate (3–12 months)", classification.get("pass_short"), "neu", None),
            ("Long-term gate (3+ years)", classification.get("pass_long"), "neu", None),
            (
                "Broad market regime",
                "Bear Market Regime: Stagger Entries"
                if classification.get("market_regime_warning")
                else (
                    "Above Nifty 50 200-DMA"
                    if classification.get("nifty_price") is not None
                    and classification.get("nifty_dma_200") is not None
                    else "Unavailable"
                ),
                "missing"
                if classification.get("market_regime_warning")
                else "pos",
                "Nifty 50 price must be above its 200-day moving average for "
                "short-term investment classification.",
            ),
            ("Lender rules", classification.get("is_lender"), "neu", None),
            ("Partial data warning", classification.get("partial_data_warning"), "missing" if classification.get("partial_data_warning") else "pos", None),
            (
                "Missing expected metrics",
                ", ".join(classification.get("missing_metrics", [])) or "None",
                "missing" if classification.get("missing_metrics") else "pos",
                None,
            ),
            (
                "Short-term failed rules",
                ", ".join(classification.get("failed_short", [])) or "None",
                "neg" if classification.get("failed_short") else "pos",
                None,
            ),
            (
                "Long-term failed rules",
                ", ".join(classification.get("failed_long", [])) or "None",
                "neg" if classification.get("failed_long") else "pos",
                None,
            ),
        ]
        add_group("Investment classification", investment_values)

        fundamental_values = _flatten_detail_values(fundamentals, limit=100)
        if fundamental_values:
            add_group(
                "Fundamentals",
                [
                    (label, value, "neu", None)
                    for label, value in fundamental_values
                ],
            )
        else:
            add_group(
                "Fundamentals",
                [("Status", "No cached fundamentals available", "missing", None)],
            )
        option_values: list[tuple[str, Any, str, str | None]] = [
            ("Options status", derivatives.get("status", "Not loaded"), "neu", None),
            ("F&O eligible", derivatives.get("is_fno_eligible"), "neu", None),
            ("Expiry", derivatives.get("expiry"), "neu", None),
            ("Open-interest PCR", derivatives.get("pcr_oi"), "neu", None),
            ("Volume PCR", derivatives.get("pcr_volume"), "neu", None),
            ("Max pain strike", derivatives.get("max_pain_strike"), "neu", None),
            ("Total call open interest", derivatives.get("total_call_oi"), "neu", None),
            ("Total put open interest", derivatives.get("total_put_oi"), "neu", None),
        ]
        greeks = derivatives.get("atm_greeks")
        if isinstance(greeks, dict):
            option_values.extend(
                (f"ATM {name.replace('_', ' ').title()}", value, "neu", None)
                for name, value in greeks.items()
            )
        add_group("Derivatives and options", option_values)

        analyst_values = [
            ("News/analyst status", news.get("status", "Not loaded"), "neu", None),
            ("Sector", news.get("sector"), "neu", None),
            ("Industry", news.get("industry"), "neu", None),
            ("Recommendation", news.get("recommendation_key"), "neu", None),
            ("Analyst count", news.get("analyst_count"), "neu", None),
            ("Average analyst target", news.get("target_mean_price"), "neu", None),
            ("Low analyst target", news.get("target_low_price"), "neu", None),
            ("High analyst target", news.get("target_high_price"), "neu", None),
            ("Business overview", news.get("business_summary"), "neu", None),
        ]
        add_group("Analyst outlook", analyst_values)
        headlines = news.get("recent_headlines")
        if isinstance(headlines, list) and headlines:
            sections.append(
                {
                    "title": "Recent news",
                    "items": [
                        {
                            "title": str(item.get("title") or "")[:500],
                            "publisher": item.get("publisher") or "Unknown publisher",
                            "published": item.get("published_at") or "Date unavailable",
                            "sentimentLabel": "Headline only; no sentiment assessment",
                            "sentiment": 0,
                        }
                        for item in headlines
                        if isinstance(item, dict) and item.get("title")
                    ],
                }
            )
        else:
            add_group(
                "Recent news",
                [("Status", "No recent headlines available", "missing", None)],
            )

        macro_values = _flatten_detail_values(macro or {}, limit=20)
        add_group(
            "Market context",
            (
                [(label, value, "neu", None) for label, value in macro_values]
                or [("Status", "Macro context not available", "missing", None)]
            ),
        )
        if isinstance(thesis, dict):
            thesis_values = [
                ("AI stance", thesis.get("stance"), "neu", None),
                ("Confidence", thesis.get("confidence_score"), "neu", None),
                ("Time horizon", thesis.get("time_horizon"), "neu", None),
                ("Thesis", thesis.get("executive_thesis"), "neu", None),
            ]
            thesis_warnings = thesis.get("data_gap_warnings")
            if isinstance(thesis_warnings, list) and thesis_warnings:
                thesis_values.append(
                    (
                        "Data caveats",
                        "; ".join(str(item) for item in thesis_warnings),
                        "neu",
                        None,
                    )
                )
            add_group("AI thesis", thesis_values)
        else:
            add_group(
                "AI thesis",
                [("Status", "Run AI thesis to generate a governed view", "neu", None)],
            )

        row["Pipeline_details"] = {
            "indicators": indicators,
            "groups": groups,
            "sections": sections,
            "context_info": context_info,
            "group_ratings": {
                "Technical indicators": {
                    "positive": sum(
                        status == "Positive"
                        for _label, _value, status in feature_checks
                    ),
                    "rated": sum(
                        status != "Unavailable"
                        for _label, _value, status in feature_checks
                    ),
                }
            },
            "replace_groups": True,
            "raw_fields": _flatten_fundamental_fields(fundamentals),
        }
        result_rows.append(row)
    return result_rows


def _handle_stage0(state: dict[str, Any], symbols: list[str]) -> None:
    if state.get("stage0_future") is not None:
        return
    _set_stage(state, 0, "running", "Preparing the selected universe.")
    state["stage0_future"] = _PIPELINE_EXECUTOR.submit(
        _stage0_prepare, symbols
    )


def _handle_stage1(
    state: dict[str, Any], instruments: list[dict[str, Any]], session_state: Any
) -> None:
    keys = [
        str(instrument.get("instrument_key") or instrument.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|")
        for instrument in instruments
    ]
    if not keys:
        _set_stage(state, 1, "refresh_required", "Load a Stage 0 equity universe first.")
        return
    token = _token()
    _set_stage(state, 1, "running", "Loading live quotes from Upstox.")
    try:
        with st.status(
            f"Loading live quotes for {len(keys)} selected stocks…",
            expanded=True,
        ) as progress:
            progress.write("Requesting batched quotes from Upstox.")
            result = get_stage1_pulse_cached(
                instrument_keys=keys,
                access_token=token,
                session_state=session_state,
                stale_while_revalidate=True,
            )
            source_labels = {
                "LIVE_API": "Live quotes fetched from Upstox.",
                "TURSO_CACHE": "Persisted quotes loaded from Turso.",
                "SESSION_CACHE": "Persisted quotes loaded from session cache.",
                "CACHE": "Persisted quotes loaded from process cache.",
                "STALE_CACHE": "Latest persisted quotes loaded from Turso.",
                "EMPTY": "No quote request was needed; no listings were selected.",
            }
            progress.update(
                label=source_labels.get(
                    result.get("source") if isinstance(result, dict) else None,
                    "Quote snapshot loaded.",
                ),
                state="complete",
                expanded=False,
            )
        if result.get("refresh_required") is True and token:
            state["stage1_future"] = _STAGE1_EXECUTOR.submit(
                get_stage1_pulse_cached,
                instrument_keys=keys,
                access_token=token,
            )
    except (OSError, RuntimeError, sqlite3.Error, TimeoutError, ValueError) as error:
        _set_stage(state, 1, "failure", _friendly_error(1, error))
        return
    state["stage1_result"] = result
    _record_stage_db_timestamp(state, 1, result.get("fetched_at"))
    quotes = result.get("quotes") if isinstance(result, dict) else {}
    count = len(quotes) if isinstance(quotes, dict) else 0
    if count == len(keys):
        _set_stage(
            state,
            1,
            "success",
            f"Persisted quote snapshot available for {count} listing(s).",
        )
    elif count:
        missing_keys = set(keys) - set(quotes)
        missing_bse = sum(key.startswith("BSE_EQ|") for key in missing_keys)
        missing_nse = len(missing_keys) - missing_bse
        missing_message = []
        if missing_bse:
            missing_message.append(f"BSE data not loaded for {missing_bse} listing(s)")
        if missing_nse:
            missing_message.append(f"NSE data not loaded for {missing_nse} listing(s)")
        _set_stage(
            state,
            1,
            "refresh_required",
            f"Live quotes loaded for {count}/{len(keys)} listings. "
            + "; ".join(missing_message)
            + ".",
        )
    else:
        bse_count = sum(key.startswith("BSE_EQ|") for key in keys)
        bse_message = (
            f" BSE data was not loaded for {bse_count} selected listing(s)."
            if bse_count
            else ""
        )
        _set_stage(
            state,
            1,
            "failure",
            "No live quotes were loaded from Upstox. Check the connection and "
            f"confirm the selected listings are supported.{bse_message}",
        )


def _consume_stage1_future(state: dict[str, Any]) -> None:
    future = state.get("stage1_future")
    if not isinstance(future, Future) or not future.done():
        return
    state["stage1_future"] = None
    try:
        result = future.result()
    except Exception as error:
        _LOGGER.exception("Background live quote refresh failed.")
        state["stage1_refresh_error"] = str(error)
        _set_stage(
            state,
            1,
            "refresh_required",
            "Showing cached quotes; background live quote refresh failed. "
            f"{error}",
        )
        return
    state["stage1_result"] = result
    _record_stage_db_timestamp(
        state,
        1,
        result.get("fetched_at") if isinstance(result, dict) else None,
    )
    quotes = result.get("quotes") if isinstance(result, dict) else {}
    count = len(quotes) if isinstance(quotes, dict) else 0
    _set_stage(
        state,
        1,
        "success" if count else "refresh_required",
        f"Live quotes refreshed for {count} listing(s) in the background.",
    )
    if state.get("stage2_attempted"):
        if isinstance(state.get("stage2_future"), Future):
            state["stage2_history_refresh_pending"] = True
        else:
            state["stage2_attempted"] = False
            state["stage3_attempted"] = False
        _set_stage(
            state,
            2,
            "running",
            "Live quotes refreshed; updating technical results from the cache.",
        )


def _stage2_batch_worker(
    instruments: list[dict[str, Any]],
    quotes: dict[str, Any],
    config: GatekeeperConfig,
    market_regime: dict[str, float | None] | None,
    progress_events: Queue,
    selected_symbols: list[str] | None = None,
) -> dict[str, Any]:
    keys = [
        str(instrument.get("instrument_key") or instrument.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|")
        for instrument in instruments
    ]
    progress_events.put(
        {"phase": "cache", "completed": 0, "total": len(keys)}
    )
    histories = load_cached_history_frames(
        STAGE0_DB_PATH,
        keys,
        limit_bars=260,
    )
    fundamental_symbols = list(
        dict.fromkeys(
            [
                *(
                    str(
                        instrument.get("symbol")
                        or instrument.get("trading_symbol")
                        or ""
                    ).strip().upper()
                    for instrument in instruments
                ),
                *(str(symbol).strip().upper() for symbol in selected_symbols or []),
            ]
        )
    )
    fundamental_symbols = [symbol for symbol in fundamental_symbols if symbol]
    fundamentals = get_fundamental_snapshots(fundamental_symbols)
    progress_events.put(
        {
            "phase": "cache",
            "completed": len(keys),
            "total": len(keys),
            "histories": len(histories),
            "fundamentals": len(fundamentals),
            "fundamental_total": len(fundamental_symbols),
        }
    )
    stage2_db_timestamp = None

    def report_screen_progress(done: int, total: int) -> None:
        if done % STAGE2_PROGRESS_INTERVAL == 0 or done == total:
            progress_events.put(
                {"phase": "screen", "completed": done, "total": total}
            )

    result = run_stage2_batch(
        instruments,
        quotes,
        histories,
        fundamentals_by_symbol=fundamentals,
        max_instruments=len(keys),
        min_avg_turnover_inr=0,
        config=config,
        session_state=None,
        market_regime=market_regime,
        on_progress=report_screen_progress,
        deduplicate_issuers=False,
    )
    decisions = result.decisions
    instruments_by_key = {
        str(instrument.get("instrument_key") or instrument.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|"): instrument
        for instrument in instruments
    }
    feature_records = []
    for decision in decisions:
        instrument = instruments_by_key.get(decision.instrument_key, {})
        symbol = str(
            instrument.get("symbol")
            or instrument.get("trading_symbol")
            or decision.symbol
        ).strip().upper()
        fundamentals_snapshot = fundamentals.get(symbol)
        if not isinstance(fundamentals_snapshot, dict):
            fundamentals_snapshot = fundamentals.get(_symbol_base(symbol), {})
        feature_records.append(
            {
                "instrument_key": decision.instrument_key,
                "symbol": decision.symbol,
                "features": decision.features,
                "quote": quotes.get(decision.instrument_key),
                "fundamentals": (
                    fundamentals_snapshot
                    if isinstance(fundamentals_snapshot, dict)
                    else {}
                ),
                "decision": decision,
            }
        )
    return {
        "decisions": decisions,
        "feature_records": feature_records,
        "fundamentals": fundamentals,
        "db_timestamp": stage2_db_timestamp,
        "cache_hit": False,
        "history_count": len(histories),
        "stock_count": len(keys),
        "fundamental_count": len(fundamentals),
        "fundamental_total": len(fundamental_symbols),
    }


def _evaluate_stage2_feature_records(
    feature_records: list[dict[str, Any]],
    config: GatekeeperConfig,
    market_regime: dict[str, float | None] | None,
) -> list[GatekeeperDecision]:
    decisions = []
    for record in feature_records:
        key = str(record.get("instrument_key") or "").strip().upper()
        symbol = str(record.get("symbol") or "").strip().upper()
        if not key or not symbol:
            continue
        quote = record.get("quote")
        features = record.get("features")
        fundamentals = record.get("fundamentals")
        decisions.append(
            evaluate_jev_gatekeeper(
                key,
                symbol,
                quote if isinstance(quote, dict) else None,
                features if isinstance(features, dict) else None,
                fundamentals if isinstance(fundamentals, dict) else {},
                config,
                market_regime,
            )
        )
    decisions.sort(key=lambda decision: (-decision.score, decision.instrument_key))
    return decisions


def _apply_cached_jev_rules(
    feature_records: list[dict[str, Any]],
    config: GatekeeperConfig,
    market_regime: dict[str, float | None] | None,
    published_at_ist: Any = None,
) -> list[GatekeeperDecision]:
    records = []
    for record in feature_records:
        quote = record.get("quote") if isinstance(record.get("quote"), dict) else {}
        features = (
            record.get("features")
            if isinstance(record.get("features"), dict)
            else {}
        )
        fundamentals = (
            record.get("fundamentals")
            if isinstance(record.get("fundamentals"), dict)
            else {}
        )
        records.append(
            {
                **record,
                "ltp": record.get("ltp", quote.get("last_price")),
                "spread_pct": record.get(
                    "spread_pct", quote.get("bid_ask_spread_pct")
                ),
                "volume": record.get("volume", quote.get("volume")),
                "adx_14": record.get("adx_14", features.get("adx_14")),
                "choppiness_14": record.get(
                    "choppiness_14", features.get("choppiness_14")
                ),
                "piotroski_f": record.get(
                    "piotroski_f",
                    _fundamental_value(
                        fundamentals, "piotroski_f_score"
                    ),
                ),
                "altman_z": record.get(
                    "altman_z",
                    _fundamental_value(fundamentals, "altman_z_score"),
                ),
                "promoter_pledge_pct": record.get(
                    "promoter_pledge_pct",
                    _fundamental_value(
                        fundamentals, "promoter_pledge_pct"
                    ),
                ),
                "history_bars": record.get(
                    "history_bars",
                    config.min_history_bars if features else 0,
                ),
                "positive_checks": _positive_indicator_count(features),
                "rel_volume": features.get("rvol_20"),
                "horizon_tag": record.get(
                    "horizon_tag",
                    record.get(
                        "investment_tag",
                        record.get("decision").investment_tag
                        if isinstance(record.get("decision"), GatekeeperDecision)
                        else "REJECT",
                    ),
                ),
                "return_1m_pct": record.get(
                    "return_1m_pct", features.get("return_1m_pct")
                ),
                "return_1d_pct": record.get(
                    "return_1d_pct", features.get("return_1d_pct")
                ),
                "return_3m_pct": record.get(
                    "return_3m_pct", features.get("return_3m_pct")
                ),
                "is_locked": record.get(
                    "is_locked", quote.get("is_circuit_locked", False)
                ),
            }
        )
    filtered = apply_jev_gatekeeper_rules(pd.DataFrame.from_records(records), {
        name: getattr(config, name)
        for name in GatekeeperConfig.__dataclass_fields__
    }, published_at_ist=published_at_ist)
    passed_keys = set(filtered.get("instrument_key", pd.Series(dtype=str)))
    spread_gate_skipped = bool(filtered.attrs.get("spread_gate_skipped"))
    decisions = []
    for record in records:
        source = record.get("decision")
        if not isinstance(source, GatekeeperDecision):
            source = evaluate_jev_gatekeeper(
                str(record.get("instrument_key") or ""),
                str(record.get("symbol") or ""),
                record.get("quote"),
                record.get("features"),
                record.get("fundamentals"),
                config,
                market_regime,
            )
        passed = source.instrument_key in passed_keys
        positive_checks = _positive_indicator_count(record.get("features"))
        horizon_tag = str(
            record.get("horizon_tag") or source.investment_tag or "REJECT"
        )
        signal = map_jev_signal(
            positive_checks,
            (record.get("features") or {}).get("rvol_20"),
            horizon_tag,
            passed,
        )
        failure_reasons = (
            jev_gate_failure_reasons(
                record, config, spread_gate_skipped=spread_gate_skipped
            )
            if not passed
            else []
        )
        if not passed and positive_checks < 8:
            failure_reasons.append(
                f"Positive checks {positive_checks}/22 below the minimum of 8"
            )
        if horizon_tag.strip().upper() == "REJECT":
            failed_horizon_checks = list(
                dict.fromkeys(
                    list(getattr(source, "failed_short", []) or [])
                    + list(getattr(source, "failed_long", []) or [])
                )
            )
            failure_reasons = [
                reason
                for reason in failure_reasons
                if not reason.startswith("Horizon REJECT:")
            ]
            failure_reasons.append(
                "Horizon REJECT: failed fundamental checks: "
                + ", ".join(failed_horizon_checks)
                if failed_horizon_checks
                else "Horizon REJECT: fundamental checks did not meet either investment horizon"
            )
        if not passed and not failure_reasons:
            failure_reasons = ["Jev Gatekeeper rules rejected this listing"]
        if signal == "REJECTED" and not failure_reasons:
            failure_reasons = [
                "Horizon REJECT: fundamental checks did not meet either investment horizon"
            ]
        classification = dict(source.investment_classification)
        classification.update(
            piotroski_f=record.get("piotroski_f"),
            altman_z=record.get("altman_z"),
            promoter_pledge_pct=record.get("promoter_pledge_pct"),
            investment_tag=horizon_tag,
        )
        decision = GatekeeperDecision(
            instrument_key=source.instrument_key,
            symbol=source.symbol,
            passed=passed,
            signal_tier=signal.replace(" ", "_"),
            score=score_technical_features(record.get("features")),
            reject_reasons=failure_reasons,
            features=dict(source.features),
            investment_classification=classification,
            pass_short=source.pass_short,
            pass_long=source.pass_long,
            failed_short=list(source.failed_short),
            failed_long=list(source.failed_long),
            partial_data_warning=source.partial_data_warning,
            investment_tag=horizon_tag,
            is_lender=source.is_lender,
            market_regime_warning=source.market_regime_warning,
        )
        decision.fund_grade_label = fundamental_grade_label(
            record.get("piotroski_f"), record.get("altman_z")
        )
        decision.gate_why_reason = gate_why_reason(
            {**record, "spread_gate_skipped": spread_gate_skipped},
            config,
            signal,
            passed,
        )
        decisions.append(decision)
    decisions.sort(key=lambda decision: (-decision.score, decision.instrument_key))
    return decisions


def _unusable_spread_count(feature_records: list[dict[str, Any]]) -> int:
    unusable = 0
    for record in feature_records:
        quote = record.get("quote")
        quote = quote if isinstance(quote, dict) else {}
        spread = record.get("spread_pct")
        if spread is None:
            spread = quote.get("bid_ask_spread_pct")
        try:
            value = float(spread)
        except (TypeError, ValueError, OverflowError):
            value = math.nan
        if not math.isfinite(value) or value < 0:
            unusable += 1
    return unusable


def _consume_stage2_progress(state: dict[str, Any]) -> None:
    events = state.get("stage2_progress_events")
    if not isinstance(events, Queue):
        return
    while True:
        try:
            state["stage2_progress"] = events.get_nowait()
        except Empty:
            return


def _refresh_stage2_fundamentals(
    symbols: list[str],
    instruments: list[dict[str, Any]],
    quotes: dict[str, Any],
    prior_fundamentals: dict[str, Any],
    decisions: dict[str, GatekeeperDecision],
    config: GatekeeperConfig,
    market_regime: dict[str, float | None] | None,
) -> dict[str, Any]:
    refreshed = get_fundamental_snapshots(symbols)
    fundamentals = dict(prior_fundamentals)
    fundamentals.update(refreshed)
    if fundamentals == prior_fundamentals:
        return {"changed": False}
    instruments_by_key = {
        str(instrument.get("instrument_key") or instrument.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|"): instrument
        for instrument in instruments
    }
    updated_decisions = {}
    for key, decision in decisions.items():
        instrument = instruments_by_key.get(key, {})
        symbol = str(
            instrument.get("symbol")
            or instrument.get("trading_symbol")
            or decision.symbol
        ).strip().upper()
        snapshot = fundamentals.get(symbol)
        if not isinstance(snapshot, dict):
            snapshot = fundamentals.get(_symbol_base(symbol), {})
        updated_decisions[key] = evaluate_jev_gatekeeper(
            key,
            decision.symbol,
            quotes.get(key),
            decision.features,
            snapshot if isinstance(snapshot, dict) else {},
            config,
            market_regime,
        )
    updated_decisions = dict(
        sorted(
            updated_decisions.items(),
            key=lambda item: (-item[1].score, item[0]),
        )
    )
    return {
        "changed": True,
        "fundamentals": fundamentals,
        "decisions": updated_decisions,
    }


def _consume_stage2_fundamentals_future(
    state: dict[str, Any],
    instruments: list[dict[str, Any]],
) -> None:
    future = state.get("stage2_fundamentals_future")
    if not isinstance(future, Future) or not future.done():
        return
    state["stage2_fundamentals_future"] = None
    try:
        refreshed = future.result()
    except Exception as error:
        _LOGGER.exception("Background fundamentals cache refresh failed.")
        state["stage2_fundamentals_error"] = str(error)
        return
    if not isinstance(refreshed, dict):
        state["stage2_fundamentals_error"] = (
            "The fundamentals cache returned an invalid refresh result."
        )
        _LOGGER.error("%s", state["stage2_fundamentals_error"])
        return
    state["stage2_fundamentals_error"] = None
    if not refreshed.get("changed"):
        return
    fundamentals = refreshed.get("fundamentals")
    decisions = refreshed.get("decisions")
    if not isinstance(fundamentals, dict) or not isinstance(decisions, dict):
        state["stage2_fundamentals_error"] = (
            "The fundamentals cache returned incomplete refresh data."
        )
        _LOGGER.error("%s", state["stage2_fundamentals_error"])
        return
    state["stage2_fundamentals"] = fundamentals
    state["stage2_decisions"] = decisions
    st.session_state["_stage2_gatekeeper_decisions"] = decisions
    quotes = (
        state.get("stage1_result", {}).get("quotes", {})
        if isinstance(state.get("stage1_result"), dict)
        else {}
    )
    quotes = quotes if isinstance(quotes, dict) else {}
    config = GatekeeperConfig(**state.get("gatekeeper_config", {}))
    decision_values = list(decisions.values())
    passed_decisions = [
        decision for decision in decision_values if decision.passed and decision.features
    ]
    state["stage2_rows"] = _stage2_table_rows(
        passed_decisions, instruments, quotes, config
    )
    state["stage2_all_rows"] = _stage2_table_rows(
        decision_values,
        instruments,
        quotes,
        config,
        include_rejected=True,
    )
    state["stage3_attempted"] = False


def _start_stage2_fundamentals_refresh(
    state: dict[str, Any],
    instruments: list[dict[str, Any]],
) -> None:
    if (
        not state.get("stage2_fundamentals_loaded")
        or isinstance(state.get("stage2_fundamentals_future"), Future)
    ):
        return
    symbols = list(
        dict.fromkeys(
            [
                *(
                    str(
                        instrument.get("symbol")
                        or instrument.get("trading_symbol")
                        or ""
                    ).strip().upper()
                    for instrument in instruments
                ),
                *(
                    str(symbol).strip().upper()
                    for symbol in state.get("selected_symbols", [])
                ),
            ]
        )
    )
    symbols = [symbol for symbol in symbols if symbol]
    if not symbols:
        return
    priority_symbols = tuple(symbols)
    if state.get("stage2_fundamentals_priority_symbols") != priority_symbols:
        prioritize_fundamentals(list(priority_symbols))
        state["stage2_fundamentals_priority_symbols"] = priority_symbols
    fundamentals = state.get("stage2_fundamentals")
    coverage = len(fundamentals) if isinstance(fundamentals, dict) else 0
    interval = 30 if coverage < len(symbols) else 300
    now = time.monotonic()
    if now - float(state.get("stage2_fundamentals_checked_at") or 0) < interval:
        return
    state["stage2_fundamentals_checked_at"] = now
    prior_fundamentals = (
        fundamentals if isinstance(fundamentals, dict) else {}
    )
    decisions = state.get("stage2_decisions")
    decisions = decisions if isinstance(decisions, dict) else {}
    stage1_result = state.get("stage1_result")
    quotes = (
        stage1_result.get("quotes")
        if isinstance(stage1_result, dict)
        and isinstance(stage1_result.get("quotes"), dict)
        else {}
    )
    state["stage2_fundamentals_future"] = _STAGE2_EXECUTOR.submit(
        _refresh_stage2_fundamentals,
        symbols,
        instruments,
        dict(quotes),
        dict(prior_fundamentals),
        dict(decisions),
        GatekeeperConfig(**state.get("gatekeeper_config", {})),
        state.get("market_regime"),
    )


def _handle_stage2(
    state: dict[str, Any],
    instruments: list[dict[str, Any]],
    config: GatekeeperConfig | None = None,
    market_regime: dict[str, float | None] | None = None,
) -> None:
    keys = [
        str(instrument.get("instrument_key") or instrument.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|")
        for instrument in instruments
    ]
    stage1 = state.get("stage1_result")
    quotes = (
        stage1.get("quotes")
        if isinstance(stage1, dict) and isinstance(stage1.get("quotes"), dict)
        else {}
    )
    if not keys:
        state["stage2_rows"] = []
        state["stage2_all_rows"] = []
        _set_stage(state, 2, "refresh_required", "Load Stage 0 before screening.")
        return
    progress_events = Queue()
    state["stage2_progress_events"] = progress_events
    state["stage2_progress"] = {
        "phase": "cache",
        "completed": 0,
        "total": len(keys),
    }
    effective_config = config or GatekeeperConfig()
    _set_stage(
        state,
        2,
        "running",
        f"Screening all {len(keys)} selected stocks in the background.",
    )
    state["stage2_future"] = _STAGE2_EXECUTOR.submit(
        _stage2_batch_worker,
        instruments,
        dict(quotes),
        effective_config,
        market_regime,
        progress_events,
        list(state.get("selected_symbols") or []),
    )


def _consume_stage2_future(
    state: dict[str, Any],
    instruments: list[dict[str, Any]],
) -> None:
    _consume_stage2_progress(state)
    future = state.get("stage2_future")
    if not isinstance(future, Future) or not future.done():
        return
    state["stage2_future"] = None
    try:
        result = future.result()
    except Exception as error:
        _LOGGER.exception("Background technical screening failed.")
        _set_stage(state, 2, "failure", _friendly_error(2, error))
        return
    if not isinstance(result, dict):
        error = ValueError("Technical screening returned an invalid result.")
        _LOGGER.error("%s", error)
        _set_stage(state, 2, "failure", _friendly_error(2, error))
        return
    decisions = result.get("decisions")
    if not isinstance(decisions, list) or not all(
        isinstance(decision, GatekeeperDecision) for decision in decisions
    ):
        error = ValueError("Technical screening returned an invalid result.")
        _LOGGER.error("%s", error)
        _set_stage(state, 2, "failure", _friendly_error(2, error))
        return
    feature_records = result.get("feature_records")
    if isinstance(feature_records, list) and all(
        isinstance(item, dict) for item in feature_records
    ):
        state["stage2_feature_records"] = feature_records
        decisions = _apply_cached_jev_rules(
            feature_records,
            GatekeeperConfig(**state.get("gatekeeper_config", {})),
            state.get("market_regime"),
            state.get("scanner_published_at_ist"),
        )
    quotes = (
        state.get("stage1_result", {}).get("quotes", {})
        if isinstance(state.get("stage1_result"), dict)
        else {}
    )
    quotes = quotes if isinstance(quotes, dict) else {}
    state["stage2_fundamentals"] = result.get("fundamentals", {})
    state["stage2_fundamentals_loaded"] = True
    state["stage2_fundamentals_checked_at"] = time.monotonic()
    state["stage2_fundamentals_error"] = None
    state["stage2_decisions"] = {
        decision.instrument_key: decision for decision in decisions
    }
    st.session_state["_stage2_gatekeeper_decisions"] = state["stage2_decisions"]
    _record_stage_db_timestamp(state, 2, result.get("db_timestamp"))
    config = GatekeeperConfig(**state.get("gatekeeper_config", {}))
    passed_decisions = [
        decision for decision in decisions if decision.passed and decision.features
    ]
    state["stage2_rows"] = _stage2_table_rows(
        passed_decisions,
        instruments,
        quotes,
        config,
    )
    state["stage2_all_rows"] = _stage2_table_rows(
        decisions,
        instruments,
        quotes,
        config,
        include_rejected=True,
    )
    feature_count = sum(bool(decision.features) for decision in decisions)
    passed_count = len(passed_decisions)
    quote_count = sum(decision.instrument_key in quotes for decision in decisions)
    stage1 = state.get("stage1_result")
    if (
        feature_count == len(decisions)
        and quote_count == len(decisions)
    ):
        rejected_count = len(decisions) - passed_count
        _set_stage(
            state,
            2,
            "success",
            f"Technical screen complete: {passed_count} passed, "
            f"{rejected_count} rejected (out of {len(decisions)} stocks).",
        )
    else:
        _set_stage(
            state,
            2,
            "refresh_required",
            _stage2_coverage_message(
                feature_count,
                quote_count,
                len(decisions),
            ),
        )


def _stage2_coverage_message(
    feature_count: int,
    quote_count: int,
    total: int,
) -> str:
    missing_history = max(0, total - feature_count)
    missing_quote = max(0, total - quote_count)
    explanations = []
    if missing_history:
        explanations.append(
            f"{missing_history} stock(s) lack sufficient local daily candle "
            "history to calculate indicators; sync history."
        )
    if missing_quote:
        explanations.append(
            f"{missing_quote} stock(s) have no live quote; refresh quotes."
        )
    return (
        f"Features: {feature_count}/{total}; quotes: {quote_count}/{total}. "
        + " ".join(explanations)
    )


def _on_table_select(
    table_key: str,
    state: dict[str, Any],
) -> None:
    component_state = st.session_state.get(table_key)
    event = (
        component_state.get("select_stock")
        if isinstance(component_state, dict)
        else None
    )
    if isinstance(event, str):
        try:
            event = json.loads(event)
        except json.JSONDecodeError:
            return
    if isinstance(event, dict):
        ticker = str(event.get("ticker") or "").strip().upper()
        if ticker:
            if ticker != state.get("selected_symbol"):
                _set_stage(state, 4, "idle")
            state["selected_symbol"] = ticker


def _selected_instrument(
    state: dict[str, Any], instruments: list[dict[str, Any]]
) -> tuple[dict[str, Any] | None, str | None]:
    symbol = state.get("selected_symbol")
    if not isinstance(symbol, str):
        return None, None
    for instrument in instruments:
        candidate = str(
            instrument.get("symbol") or instrument.get("trading_symbol") or ""
        ).strip().upper()
        if instrument.get("segment") == "BSE_EQ" and not candidate.endswith(".BO"):
            candidate += ".BO"
        if candidate == symbol:
            key = str(
                instrument.get("instrument_key") or instrument.get("key") or ""
            ).strip().upper().replace(":", "|")
            return instrument, key
    return None, None


def _stage3_batch_worker(
    passed_decisions: list[GatekeeperDecision],
    instruments: list[dict[str, Any]],
    quotes: dict[str, Any],
    token: str,
    progress_events: Queue[dict[str, Any]],
    enriched_keys: set[str] | None = None,
    include_rejected: bool = False,
    bulk_cache_lookup: bool = False,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    by_key = {
        str(instrument.get("instrument_key") or instrument.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|"): instrument
        for instrument in instruments
    }
    results: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    ordered = sorted(
        (
            decision
            for decision in passed_decisions
            if include_rejected or decision.passed and decision.features
        ),
        key=lambda decision: (
            decision.instrument_key in (enriched_keys or set()),
            _STAGE3_TIER_ORDER.get(decision.signal_tier, 3),
            -decision.score,
            decision.instrument_key,
        ),
    )
    total = len(ordered)
    if bulk_cache_lookup and ordered:
        cache_listings = []
        for decision in ordered:
            instrument = by_key.get(decision.instrument_key)
            if instrument is None:
                continue
            symbol = str(
                instrument.get("symbol")
                or instrument.get("trading_symbol")
                or decision.symbol
            ).strip().upper()
            is_bse = instrument.get("segment") == "BSE_EQ"
            if is_bse and not symbol.endswith(".BO"):
                symbol += ".BO"
            cache_listings.append({
                "instrument_key": decision.instrument_key,
                "symbol": symbol,
                "exchange": "BSE" if is_bse else "NSE",
            })
        cached_hits = load_cached_stage3_enrichment(cache_listings, token)
        results.update(cached_hits)
        for key, enrichment in cached_hits.items():
            progress_events.put(
                {
                    "completed": len(cached_hits),
                    "enriched_delta": 1,
                    "current": key,
                    "result_key": key,
                    "result": enrichment,
                }
            )
        ordered = [
            decision
            for decision in ordered
            if decision.instrument_key not in cached_hits
        ]
    progress_events.put(
        {
            "completed": len(results),
            "enriched": len(results),
            "total": total,
            "current": "",
        }
    )
    def enrich(decision: GatekeeperDecision) -> tuple[str, str, dict[str, Any]]:
        key = decision.instrument_key
        instrument = by_key.get(key)
        if instrument is None:
            raise ValueError("Listing is no longer available in the selected universe.")
        symbol = str(
            instrument.get("symbol")
            or instrument.get("trading_symbol")
            or decision.symbol
        ).strip().upper()
        if instrument.get("segment") == "BSE_EQ" and not symbol.endswith(".BO"):
            symbol += ".BO"
        quote = quotes.get(key)
        enrichment = get_stage3_enrichment_cached(
            db_path=STAGE0_DB_PATH,
            instrument_key=key,
            symbol=symbol,
            access_token=token,
            exchange="BSE" if instrument.get("segment") == "BSE_EQ" else "NSE",
            is_fno_eligible=(
                instrument.get("is_fno")
                if isinstance(instrument.get("is_fno"), bool)
                else None
            ),
            spot_price=(
                quote.get("last_price")
                if isinstance(quote, dict)
                else None
            ),
        )
        return key, symbol, enrichment

    completed = len(results)
    fetched_completed = 0
    with ThreadPoolExecutor(
        max_workers=_STAGE3_MAX_CONCURRENCY,
        thread_name_prefix="equity-stage3",
    ) as executor:
        futures = {executor.submit(enrich, decision): decision for decision in ordered}
        progress_events.put(
            {
                "current": f"up to {_STAGE3_MAX_CONCURRENCY} stocks in parallel",
                "in_flight": min(_STAGE3_MAX_CONCURRENCY, len(futures)),
            }
        )
        for future in as_completed(futures):
            decision = futures[future]
            completed += 1
            fetched_completed += 1
            try:
                key, symbol, enrichment = future.result()
            except (OSError, RuntimeError, sqlite3.Error, TimeoutError, ValueError) as error:
                symbol = decision.symbol
                errors[symbol] = _friendly_error(3, error, symbol)
                progress_events.put(
                    {
                        "completed": completed,
                        "current": symbol,
                        "in_flight": min(
                            _STAGE3_MAX_CONCURRENCY,
                            len(futures) - fetched_completed,
                        ),
                    }
                )
                continue
            results[key] = enrichment
            progress_events.put(
                {
                    "completed": completed,
                    "enriched_delta": 1,
                    "current": symbol,
                    "result_key": key,
                    "result": enrichment,
                    "in_flight": min(
                        _STAGE3_MAX_CONCURRENCY,
                        len(futures) - fetched_completed,
                    ),
                }
            )
    return results, errors


def _consume_visible_stage3_future(state: dict[str, Any]) -> None:
    _consume_visible_stage3_events(state)
    future = state.get("visible_stage3_future")
    if not isinstance(future, Future) or not future.done():
        return
    state["visible_stage3_future"] = None
    try:
        results, errors = future.result()
    except Exception as error:
        _LOGGER.exception("Visible-page Stage 3 enrichment failed.")
        state["stage3_errors"] = {
            **state.get("stage3_errors", {}),
            "visible_page": str(error),
        }
        state["visible_stage3_symbols"] = set()
        state["visible_stage3_progress_events"] = None
        _set_stage(
            state,
            3,
            "refresh_required",
            f"Visible-page enrichment failed: {_friendly_error(3, error)}",
        )
        return
    if isinstance(results, dict):
        state.setdefault("stage3_results", {}).update(results)
    if isinstance(errors, dict):
        state.setdefault("stage3_errors", {}).update(errors)
    pending = state.get("visible_stage3_symbols")
    state["visible_stage3_symbols"] = set()
    state["visible_stage3_progress_events"] = None
    if not errors:
        _set_stage(
            state,
            3,
            "success",
            "Enrichment is ready for the visible scanner page.",
        )
    elif pending:
        _set_stage(
            state,
            3,
            "refresh_required",
            f"Visible-page enrichment completed with {len(errors)} unavailable item(s).",
        )


def _consume_visible_stage3_events(state: dict[str, Any]) -> bool:
    events = state.get("visible_stage3_progress_events")
    if not isinstance(events, Queue):
        return False
    changed = False
    while True:
        try:
            event = events.get_nowait()
        except Empty:
            return changed
        key = event.get("result_key")
        result = event.get("result")
        if isinstance(key, str) and isinstance(result, dict):
            state.setdefault("stage3_results", {})[key] = result
            _record_stage_db_timestamp(state, 3, result.get("fetched_at"))
            changed = True


def _start_stage3_batch(
    state: dict[str, Any],
    instruments: list[dict[str, Any]],
    *,
    include_rejected: bool = False,
) -> None:
    state["stage3_attempted"] = True
    state["stage3_include_rejected"] = include_rejected
    passed = [
        decision
        for decision in state.get("stage2_decisions", {}).values()
        if include_rejected or decision.passed and decision.features
    ]
    if not passed:
        if include_rejected and state.get("selected_symbols"):
            _set_stage(
                state,
                3,
                "refresh_required",
                "No selected portfolio holding has a matching exchange listing "
                "for enrichment.",
            )
        else:
            _set_stage(
                state,
                3,
                "success",
                "No stocks passed Stage 2; no enrichment needed.",
            )
        return
    token = _token()
    if not token:
        _set_stage(
            state,
            3,
            "failure",
            "Connect Upstox or configure UPSTOX_ANALYTICS_TOKEN to load stock "
            "enrichment for the selected stocks.",
        )
        return
    stage1 = state.get("stage1_result")
    quotes = stage1.get("quotes") if isinstance(stage1, dict) else {}
    progress_events: Queue[dict[str, Any]] = Queue()
    state["stage3_progress_events"] = progress_events
    state["stage3_progress"] = {
        "completed": 0,
        "enriched": 0,
        "total": len(passed),
        "current": "Starting",
    }
    state["stage3_errors"] = {}
    existing_results = state.get("stage3_results")
    enriched_keys = (
        set(existing_results)
        if isinstance(existing_results, dict)
        else set()
    )
    _set_stage(
        state,
        3,
        "running",
        f"Loading cached enrichment and updating missing data for "
        f"{len(passed)} selected stocks in the background.",
    )
    state["stage3_future"] = _PIPELINE_EXECUTOR.submit(
        _stage3_batch_worker,
        passed,
        instruments,
        quotes if isinstance(quotes, dict) else {},
        token,
        progress_events,
        enriched_keys,
        include_rejected,
    )


def _stage3_coverage_message(
    results: dict[str, dict[str, Any]],
) -> tuple[int, str, bool]:
    feed_statuses: dict[str, dict[str, int]] = {
        "derivatives": {},
        "news/consensus": {},
    }
    rate_limited_endpoints: dict[str, dict[str, Any]] = {}
    available_feeds = 0
    actionable_gaps = False
    for enrichment in results.values():
        for label, section_key in (
            ("derivatives", "derivatives"),
            ("news/consensus", "news_and_consensus"),
        ):
            section = enrichment.get(section_key)
            status = (
                str(section.get("status") or "UNAVAILABLE").upper()
                if isinstance(section, dict)
                else "UNAVAILABLE"
            )
            statuses = feed_statuses[label]
            statuses[status] = statuses.get(status, 0) + 1
            available_feeds += status == "OK"
            if label == "derivatives" and status == "RATE_LIMITED":
                endpoint = str(section.get("endpoint") or "unknown options endpoint")
                endpoint_status = rate_limited_endpoints.setdefault(
                    endpoint, {"count": 0, "retry_after_seconds": None}
                )
                endpoint_status["count"] += 1
                retry_after = section.get("retry_after_seconds")
                if isinstance(retry_after, (int, float)) and retry_after > 0:
                    prior = endpoint_status["retry_after_seconds"]
                    endpoint_status["retry_after_seconds"] = max(
                        float(prior or 0), float(retry_after)
                    )

    explanations = {
        "NOT_FNO": "no active listed options; expected for non-F&O stocks",
        "RATE_LIMITED": "the provider rate-limited this request",
        "UNAVAILABLE": "the provider did not return this feed",
        "NOT_LOADED": "this feed has not been loaded",
    }
    gap_details = []
    for label, statuses in feed_statuses.items():
        for status, count in sorted(statuses.items()):
            if status == "OK":
                continue
            if label == "derivatives" and status == "RATE_LIMITED":
                continue
            actionable_gaps = actionable_gaps or status != "NOT_FNO"
            explanation = explanations.get(status, f"provider status {status}")
            gap_details.append(f"{label}: {status} for {count} ({explanation})")
    for endpoint, endpoint_status in sorted(rate_limited_endpoints.items()):
        retry_after = endpoint_status["retry_after_seconds"]
        retry_note = (
            f"; provider requested retry after {int(retry_after)}s"
            if retry_after is not None
            else ""
        )
        gap_details.append(
            f"derivatives: RATE_LIMITED for {endpoint_status['count']} "
            f"(Upstox {endpoint} endpoint{retry_note})"
        )
        actionable_gaps = True

    total_feeds = 2 * len(results)
    summary = (
        f"{available_feeds}/{total_feeds} feeds available "
        f"(two feeds per stock across {len(results)} stock(s))."
    )
    if gap_details:
        summary += " " + "; ".join(gap_details) + "."
    return available_feeds, summary, actionable_gaps


def _consume_stage3_future(state: dict[str, Any]) -> None:
    future = state.get("stage3_future")
    progress = state.get("stage3_progress") or {}
    events = state.get("stage3_progress_events")
    if isinstance(events, Queue):
        while True:
            try:
                event = events.get_nowait()
            except Empty:
                break
            result_key = event.pop("result_key", None)
            if result_key is not None:
                result = event.pop("result")
                state.setdefault("stage3_results", {})[result_key] = result
                _record_stage_db_timestamp(
                    state,
                    3,
                    result.get("fetched_at") if isinstance(result, dict) else None,
                )
            enriched_delta = int(event.pop("enriched_delta", 0))
            progress["enriched"] = int(progress.get("enriched", 0)) + enriched_delta
            progress.update(event)
        state["stage3_progress"] = progress
    if not isinstance(future, Future):
        return
    if not future.done():
        _set_stage(
            state,
            3,
            "running",
            f"Processed {progress.get('completed', 0)} of "
            f"{progress.get('total', 0)} stocks"
            + (
                f" · {progress.get('in_flight', 0)} requests active; "
                f"last completed {progress['current']}."
                if progress.get("current")
                else "."
            ),
        )
        return
    try:
        results, errors = future.result()
    except (OSError, RuntimeError, sqlite3.Error, TimeoutError, ValueError) as error:
        _set_stage(state, 3, "failure", _friendly_error(3, error))
    else:
        state.setdefault("stage3_results", {}).update(results)
        for result in results.values():
            _record_stage_db_timestamp(
                state,
                3,
                result.get("fetched_at") if isinstance(result, dict) else None,
            )
        state["stage3_errors"] = errors
        available_feeds, coverage_message, actionable_feed_gaps = (
            _stage3_coverage_message(results)
        )
        has_feed_gaps = available_feeds < 2 * len(results)
        if errors and not results:
            _set_stage(
                state,
                3,
                "failure",
                f"Enrichment failed for all {len(errors)} selected stocks. "
                f"{next(iter(errors.values()))}",
            )
        elif errors:
            _set_stage(
                state,
                3,
                "refresh_required",
                f"Enrichment loaded for {len(results)} of "
                f"{progress.get('total', len(results) + len(errors))} stocks; "
                f"{len(errors)} could not be loaded. {next(iter(errors.values()))}",
            )
        elif state.get("stage3_include_rejected") and (
            missing_count := max(
                0,
                len(state.get("selected_symbols", [])) - len(results) - len(errors),
            )
        ):
            _set_stage(
                state,
                3,
                "refresh_required",
                f"Enrichment loaded for {len(results)} of "
                f"{len(state.get('selected_symbols', []))} portfolio holdings; "
                f"{missing_count} have no matching exchange listing to enrich.",
            )
        elif has_feed_gaps:
            _set_stage(
                state,
                3,
                "refresh_required" if actionable_feed_gaps else "success",
                f"Enrichment loaded for {len(results)} stocks; {coverage_message}",
            )
        else:
            _set_stage(
                state,
                3,
                "success",
                f"Enrichment loaded for all {len(results)} selected stocks.",
            )
    state["stage3_future"] = None


def _stage4_batch_worker(
    governed_contexts: list[Any],
    api_key: str,
    progress_events: Queue,
    initial_errors: dict[str, str],
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    def report_progress(event: dict[str, Any]) -> None:
        adjusted = dict(event)
        adjusted["completed"] = int(adjusted.get("completed") or 0) + len(
            initial_errors
        )
        adjusted["total"] = int(adjusted.get("total") or 0) + len(initial_errors)
        progress_events.put(adjusted)

    results, errors = run_batch_ai_thesis_for_passed_stocks(
        governed_contexts,
        api_key,
        chunk_size=30,
        max_concurrency=3,
        progress_callback=report_progress,
    )
    errors = {**initial_errors, **errors}
    return results, errors


def _consume_stage4_future(state: dict[str, Any]) -> None:
    future = state.get("stage4_future")
    progress = state.get("stage4_progress") or {}
    events = state.get("stage4_progress_events")
    if isinstance(events, Queue):
        while True:
            try:
                event = events.get_nowait()
            except Empty:
                break
            result_key = event.pop("result_key", None)
            if result_key is not None:
                result = event.pop("result")
                state["stage4_results"][result_key] = result
                _record_stage_db_timestamp(
                    state,
                    4,
                    result.get("created_at") if isinstance(result, dict) else None,
                )
            error_key = event.pop("error_key", None)
            if error_key is not None:
                state.setdefault("stage4_errors", {})[error_key] = event.pop("error")
            progress.update(event)
        state["stage4_progress"] = progress
    if not isinstance(future, Future):
        return
    if not future.done():
        chunk_label = (
            f"Analyzing chunk {progress['chunk']}/{progress['chunks']}; "
            if progress.get("chunk") and progress.get("chunks")
            else ""
        )
        _set_stage(
            state,
            4,
            "running",
            f"{chunk_label}generated theses for {progress.get('completed', 0)} of "
            f"{progress.get('total', 0)} passed stocks"
            + (
                f"; currently processing {progress['current']}."
                if progress.get("current")
                else "."
            ),
        )
        return
    try:
        results, errors = future.result()
    except (
        JevFirewallError,
        OSError,
        RuntimeError,
        sqlite3.Error,
        TimeoutError,
        ValueError,
    ) as error:
        _set_stage(state, 4, "failure", _friendly_error(4, error))
    else:
        state["stage4_results"].update(results)
        for result in results.values():
            _record_stage_db_timestamp(
                state,
                4,
                result.get("created_at") if isinstance(result, dict) else None,
            )
        total = int(progress.get("total", len(results) + len(errors)))
        if errors and not results:
            _set_stage(
                state,
                4,
                "failure",
                f"AI thesis failed for all {total} passed stocks. "
                f"{next(iter(errors.values()))}",
            )
        elif errors:
            _set_stage(
                state,
                4,
                "refresh_required",
                f"Generated {len(results)} of {total} passed-stock theses; "
                f"{len(errors)} failed or lacked required Stage 3 data. "
                f"{next(iter(errors.values()))}",
            )
        else:
            _set_stage(
                state,
                4,
                "success",
                f"AI theses generated for all {total} passed stocks.",
            )
    state["stage4_future"] = None
    state["stage4_progress_events"] = None


def _start_stage4_batch(
    state: dict[str, Any],
    instruments: list[dict[str, Any]],
    stage0_snapshot: dict[str, Any] | None,
    quotes: dict[str, Any],
    stage1_fetched_at: Any,
    *,
    instrument_keys: set[str] | None = None,
) -> None:
    if isinstance(state.get("stage4_future"), Future):
        _set_stage(state, 4, "running", "AI thesis batch is already running.")
        return
    screened_candidates = _stage4_screened_candidates(
        state, instruments, quotes, instrument_keys
    )
    if not screened_candidates:
        _set_stage(state, 4, "refresh_required", "No Stage 2-passed stocks are available.")
        return
    available_enrichment = state.get("stage3_results")
    available_enrichment = (
        available_enrichment if isinstance(available_enrichment, dict) else {}
    )
    instruments_by_key = {
        str(instrument.get("instrument_key") or instrument.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|"): instrument
        for instrument in instruments
    }
    macro = stage0_snapshot.get("macro") if isinstance(stage0_snapshot, dict) else None
    decisions = state.get("stage2_decisions", {})
    enrichments = state.get("stage3_results", {})
    work_items: list[Any] = []
    errors: dict[str, str] = {}
    symbols_by_key: dict[str, tuple[str, str]] = {}
    for candidate in screened_candidates:
        symbol = candidate["symbol"]
        exchange = candidate["exchange"]
        key = candidate["instrument_key"]
        symbols_by_key[key] = (symbol, exchange)
    prompt_candidates = [
        {name: value for name, value in candidate.items() if name != "instrument_key"}
        for candidate in screened_candidates
    ]
    fundamentals_by_symbol = state.get("stage2_fundamentals", {})
    fundamentals_by_symbol = (
        fundamentals_by_symbol if isinstance(fundamentals_by_symbol, dict) else {}
    )
    for key, (symbol, exchange) in symbols_by_key.items():
        enrichment = enrichments.get(key) if isinstance(enrichments, dict) else None
        data_gap_warnings = []
        if not isinstance(enrichment, dict):
            instrument = instruments_by_key.get(key, {})
            enrichment = {
                "derivatives": {
                    "status": (
                        "NOT_FNO"
                        if instrument.get("is_fno") is False
                        else "UNAVAILABLE"
                    )
                },
                "news_and_consensus": {"status": "UNAVAILABLE"},
                "fetched_at": None,
            }
        if (
            not enrichment.get("fetched_at")
            or not isinstance(enrichment.get("derivatives"), dict)
            or not isinstance(enrichment.get("news_and_consensus"), dict)
        ):
            data_gap_warnings.append(
                "Stage 3 data is not enriched in DB yet; do not infer options, "
                "analyst consensus, or recent headlines."
            )
        instrument = instruments_by_key[key]
        decision = decisions.get(key) if isinstance(decisions, dict) else None
        quote = quotes.get(key) if isinstance(quotes, dict) else None
        try:
            governed = build_governed_ai_payload(
                instrument_key=key,
                symbol=_symbol_base(symbol),
                exchange=exchange,
                stage0_macro=macro,
                stage0_macro_fetched_at=(
                    stage0_snapshot.get("macro_updated_at")
                    if isinstance(stage0_snapshot, dict)
                    else None
                ),
                stage1_quote=quote,
                stage1_quote_fetched_at=stage1_fetched_at,
                stage2_decision=decision,
                stage3_enrichment=enrichment,
                fundamentals=fundamentals_by_symbol.get(
                    symbol, fundamentals_by_symbol.get(_symbol_base(symbol))
                ),
                screened_candidates=prompt_candidates,
                allow_stale_quote=True,
                data_gap_warnings=data_gap_warnings,
            )
        except (JevFirewallError, OSError, RuntimeError, sqlite3.Error, TimeoutError, ValueError) as error:
            errors[key] = f"{symbol}: {error}"
            continue
        work_items.append(governed)
    if not work_items:
        _set_stage(
            state,
            4,
            "failure",
            f"Couldn't prepare a thesis for any of the {len(screened_candidates)} "
            f"screened stocks. {next(iter(errors.values()), '')}",
        )
        return
    try:
        api_key = _stage4_gemini_api_key()
        if not api_key:
            raise ValueError("A Gemini API key is required.")
    except (OSError, RuntimeError, sqlite3.Error, TimeoutError, ValueError) as error:
        _set_stage(state, 4, "failure", _friendly_error(4, error))
        return
    progress_events: Queue = Queue()
    state["stage4_progress"] = {
        "completed": 0,
        "total": len(screened_candidates),
        "current": "",
    }
    state["stage4_errors"] = dict(errors)
    state["stage4_progress_events"] = progress_events
    state["stage4_future"] = _STAGE4_EXECUTOR.submit(
        _stage4_batch_worker,
        work_items,
        api_key,
        progress_events,
        errors,
    )
    _set_stage(
        state,
        4,
        "running",
        f"Analyzing {len(work_items)} passed stocks in chunks of up to 30.",
    )


def _stage4_screened_candidates(
    state: dict[str, Any],
    instruments: list[dict[str, Any]],
    quotes: dict[str, Any],
    instrument_keys: set[str] | None = None,
) -> list[dict[str, Any]]:
    instruments_by_key = {
        str(item.get("instrument_key") or item.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|"): item
        for item in instruments
    }
    screened_candidates = []
    decisions = state.get("stage2_decisions", {})
    passed_rows = state.get("stage2_rows", [])
    if not isinstance(decisions, dict) or not isinstance(passed_rows, list):
        return screened_candidates
    for row in passed_rows:
        if not isinstance(row, dict):
            continue
        candidate_key = (
            str(row.get("Instrument_key") or row.get("instrument_key") or "")
            .strip()
            .upper()
            .replace(":", "|")
        )
        if instrument_keys is not None and candidate_key not in instrument_keys:
            continue
        candidate_decision = decisions.get(candidate_key)
        if candidate_decision is None:
            continue
        if not candidate_decision.passed or not candidate_decision.features:
            continue
        candidate_instrument = instruments_by_key.get(candidate_key, {})
        candidate_symbol = str(
            candidate_instrument.get("symbol")
            or candidate_instrument.get("trading_symbol")
            or candidate_decision.symbol
        ).strip().upper()
        if (
            candidate_instrument.get("segment") == "BSE_EQ"
            and not candidate_symbol.endswith(".BO")
        ):
            candidate_symbol += ".BO"
        candidate_quote = quotes.get(candidate_key, {})
        candidate_features = candidate_decision.features
        screened_candidates.append(
            {
                "instrument_key": candidate_key,
                "symbol": candidate_symbol,
                "exchange": (
                    "BSE"
                    if candidate_instrument.get("segment") == "BSE_EQ"
                    else "NSE"
                ),
                "gatekeeper_tier": candidate_decision.signal_tier,
                "gatekeeper_score": candidate_decision.score,
                "last_price": (
                    candidate_quote.get("last_price")
                    if isinstance(candidate_quote, dict)
                    else candidate_features.get("last_price")
                ),
                "rsi_14": candidate_features.get("rsi_14"),
                "adx_14": candidate_features.get("adx_14"),
                "relative_volume_20d": candidate_features.get("rvol_20"),
            }
        )
    return screened_candidates


def _stage4_ranked_shortlist(state: dict[str, Any]) -> list[dict[str, Any]]:
    results = state.get("stage4_results")
    rows = state.get("stage2_rows")
    if not isinstance(results, dict) or not isinstance(rows, list):
        return []
    shortlist = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = (
            str(row.get("Instrument_key") or row.get("instrument_key") or "")
            .strip()
            .upper()
            .replace(":", "|")
        )
        result = results.get(key)
        thesis = result.get("thesis") if isinstance(result, dict) else None
        if not isinstance(thesis, dict):
            continue
        try:
            confidence = float(thesis.get("confidence_score"))
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(confidence):
            continue
        shortlist.append(
            {
                "instrument_key": key,
                "ticker": str(row.get("Ticker") or thesis.get("symbol") or ""),
                "horizon": str(thesis.get("time_horizon") or ""),
                "confidence_score": confidence,
                "confidence": (
                    "HIGH"
                    if confidence >= 0.8
                    else "MEDIUM"
                    if confidence >= 0.55
                    else "LOW"
                ),
                "stance": str(thesis.get("stance") or ""),
                "entry": thesis.get("entry_price"),
                "stop": thesis.get("stop_loss"),
                "target": thesis.get("target_price"),
                "summary": str(thesis.get("executive_thesis") or ""),
            }
        )
    return sorted(
        shortlist,
        key=lambda item: (-item["confidence_score"], item["ticker"].casefold()),
    )


def _stage_counts(
    state: dict[str, Any],
    instruments: list[dict[str, Any]],
) -> list[int]:
    keys = [
        str(instrument.get("instrument_key") or instrument.get("key") or "")
        .strip()
        .upper()
        .replace(":", "|")
        for instrument in instruments
    ]
    stage1 = state.get("stage1_result")
    quotes = stage1.get("quotes", {}) if isinstance(stage1, dict) else {}
    stage2 = state.get("stage2_decisions", {})
    screened_count = sum(
        key in stage2
        for key in keys
    ) if isinstance(stage2, dict) else 0
    stage3_keys = (
        list(keys)
        if state.get("stage3_include_rejected")
        else [
            key
            for key, decision in stage2.items()
            if key in keys
            and getattr(decision, "passed", False)
            and bool(getattr(decision, "features", None))
        ]
    ) if isinstance(stage2, dict) else []
    stage3_total = len(stage3_keys)
    stage3_count = sum(
        key in state["stage3_results"] for key in stage3_keys
    )
    progress_count = int((state.get("stage3_progress") or {}).get("enriched", 0))
    return [
        len(instruments),
        len(quotes) if isinstance(quotes, dict) else 0,
        screened_count,
        min(stage3_total, max(stage3_count, progress_count)),
        sum(key in state["stage4_results"] for key in keys),
    ]


def _stage_display_status(state: dict[str, Any], index: int) -> str:
    """Keep completed earlier stages visibly complete while a later stage runs."""
    status = state["statuses"][index]
    if (
        index == 2
        and state.get("stage2_provisional_status") is not None
        and status != "failure"
    ):
        return "success"
    if index == 1 and status not in {"failure", "refresh_required"}:
        stage1 = state.get("stage1_result")
        quotes = stage1.get("quotes") if isinstance(stage1, dict) else None
        if (
            state.get("stage2_attempted")
            and isinstance(quotes, dict)
            and quotes
        ):
            return "success"
    return status


def _stage_updated_label(state: dict[str, Any], index: int) -> str:
    updated_at = state.get("stage_updated_at")
    timestamp = (
        updated_at[index]
        if isinstance(updated_at, list) and len(updated_at) > index
        else None
    )
    if not isinstance(timestamp, (int, float)):
        return "No database timestamp"
    local_time = datetime.fromtimestamp(
        float(timestamp), timezone.utc
    ).astimezone(_IST)
    return (
        "DB · "
        + local_time.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        + "+05:30"
    )


def _ist_label(value: Any) -> str:
    try:
        timestamp = float(value)
    except (TypeError, ValueError, OverflowError):
        return "time unavailable"
    if not math.isfinite(timestamp):
        return "time unavailable"
    return datetime.fromtimestamp(timestamp, timezone.utc).astimezone(
        _IST
    ).strftime("%d %b %Y, %H:%M IST")


def _stage2_editor_disabled(state: dict[str, Any]) -> bool:
    return state["statuses"][4] == "running"


def _stage2_editor_help(state: dict[str, Any]) -> str:
    if state["statuses"][4] == "running":
        return "JEv rules are locked while Stage 4 AI analysis is running."
    return "Edit enabled Jev rules and thresholds; cache hydration continues in the background."


def _stage_totals(
    selected_count: int,
    instruments: list[dict[str, Any]],
    state: dict[str, Any],
    *,
    enrich_rejected: bool = False,
) -> list[int]:
    decisions = state.get("stage2_decisions", {})
    passed_count = (
        sum(
            decision.passed and bool(decision.features)
            for decision in decisions.values()
        )
        if isinstance(decisions, dict)
        else 0
    )
    return [
        selected_count,
        len(instruments),
        selected_count if enrich_rejected else len(instruments),
        selected_count if enrich_rejected else passed_count,
        selected_count if enrich_rejected else passed_count,
    ]


def _technical_count_label(
    state: dict[str, Any],
    _screened_count: int,
    total: int,
) -> str:
    decisions = state.get("stage2_decisions", {})
    passed_count = (
        sum(
            decision.passed and bool(decision.features)
            for decision in decisions.values()
        )
        if total > 0 and isinstance(decisions, dict)
        else 0
    )
    return f"P{passed_count} / {total}"


def _render_equity_pipeline(
    *,
    scope: str,
    suggested_symbols: list[str] | None = None,
) -> None:
    """Render the focused scanner controls, five pipeline actions, and table."""
    from brokers.factory import TICKER_MAP
    from features.equities.scanner import (
        _equity_labels,
        build_scan_table_payload,
    )
    from features.equities.scan_table import (
        _add_instrument_keys_to_cart,
        show_scan_table,
    )

    prefix = scope.lower().replace(" ", "_")
    stage0_session = st.session_state.get("_stage0_bootstrap")
    try:
        scanner_meta = read_equity_scanner_meta("ALL_NSE_BSE")
    except (OSError, RuntimeError, sqlite3.Error, TimeoutError, ValueError):
        scanner_meta = None
    scanner_snapshot = None
    try:
        stage0_snapshot = read_stage0_cache()
    except sqlite3.Error as error:
        st.error(f"Could not read the Stage 0 cache: {error}")
        stage0_snapshot = None
    universe = (
        stage0_snapshot.get("universe")
        if isinstance(stage0_snapshot, dict)
        and isinstance(stage0_snapshot.get("universe"), list)
        else stage0_session.get("universe")
        if isinstance(stage0_session, dict)
        and isinstance(stage0_session.get("universe"), list)
        else []
    )
    if not universe and not isinstance(scanner_meta, dict):
        try:
            scanner_snapshot = read_equity_scanner_snapshot()
        except (OSError, RuntimeError, sqlite3.Error, TimeoutError, ValueError):
            scanner_snapshot = None
        if isinstance(scanner_snapshot, dict):
            universe = [
                item.get("payload", {}).get("instrument")
                for item in scanner_snapshot.get("rows", [])
                if isinstance(item, dict)
                and isinstance(item.get("payload"), dict)
                and isinstance(item["payload"].get("instrument"), dict)
            ]
    master = pd.DataFrame(
        [
            {
                "Symbol": (
                    f"{_symbol_base(item.get('symbol', ''))}.BO"
                    if item.get("segment") == "BSE_EQ"
                    else _symbol_base(item.get("symbol", ""))
                ),
                "Ticker": (
                    f"{_symbol_base(item.get('symbol', ''))}.BO"
                    if item.get("segment") == "BSE_EQ"
                    else _symbol_base(item.get("symbol", ""))
                ),
                "Company": item.get("name", item.get("symbol", "")),
                "ISIN": item.get("isin", ""),
                "Exchange": (
                    "NSE" if item.get("segment") == "NSE_EQ" else "BSE"
                ),
            }
            for item in universe
            if isinstance(item, dict)
        ],
        columns=["Symbol", "Ticker", "Company", "ISIN", "Exchange"],
    )
    labels = _equity_labels(master)
    listed_symbols = set(labels)
    available_symbols = listed_symbols | set(TICKER_MAP)
    for candidate in suggested_symbols or []:
        base = _symbol_base(candidate)
        if base:
            available_symbols.add(base)
            labels.setdefault(base, base)
    universe_options = (
        "Select stocks to scan",
        "All listed stocks (NSE + BSE)",
        "NSE-listed stocks",
        "BSE-listed stocks",
        "Portfolio holdings",
        "Pick individual stocks",
    )
    universe_key = f"market_{prefix}_scan_universe"
    universe_initialized_key = f"{universe_key}_initialized"
    scanner_store = _scanner_state_store()
    persisted_universe = st.session_state.get("scanner_persisted_universe")
    if (
        universe_key not in st.session_state
        and isinstance(persisted_universe, str)
        and persisted_universe in universe_options
    ):
        st.session_state[universe_key] = persisted_universe
    if not st.session_state.get(universe_initialized_key):
        if st.session_state.get(universe_key) == "All listed stocks (NSE + BSE)":
            st.session_state[universe_key] = "Select stocks to scan"
        st.session_state[universe_initialized_key] = True
    if st.session_state.get(universe_key) not in universe_options:
        st.session_state[universe_key] = "Select stocks to scan"
    st.selectbox(
        "Choose which stocks to scan",
        options=universe_options,
        key=universe_key,
        help="Choose the equity universe for all five pipeline stages.",
    )
    selected_universe = st.session_state[universe_key]
    st.session_state["scanner_persisted_universe"] = selected_universe
    if selected_universe == "Select stocks to scan":
        symbols = []
    elif selected_universe == "All listed stocks (NSE + BSE)":
        symbols = sorted(listed_symbols or available_symbols)
    elif selected_universe in {"NSE-listed stocks", "BSE-listed stocks"}:
        exchange = selected_universe.split("-", 1)[0]
        symbols = sorted(_symbols_for_exchange(master, exchange))
    elif selected_universe == "Portfolio holdings":
        symbols = []
        for key in ("equity_holdings", "portfolio"):
            holdings = st.session_state.get(key)
            if isinstance(holdings, pd.DataFrame) and "Ticker" in holdings.columns:
                for ticker in holdings["Ticker"].dropna().astype(str):
                    normalized = ticker.strip().upper()
                    if normalized.endswith(".NS"):
                        normalized = normalized.removesuffix(".NS")
                    elif not normalized.endswith(".BO"):
                        normalized = _symbol_base(normalized)
                    if normalized:
                        symbols.append(normalized)
        symbols = sorted(set(symbols))
        for symbol in symbols:
            labels.setdefault(symbol, symbol)
    else:
        watchlist_key = f"market_{prefix}_scan_symbols"
        if watchlist_key not in st.session_state:
            st.session_state[watchlist_key] = list(
                st.session_state.get("scanner_persisted_symbols", [])
            )
        st.session_state[watchlist_key] = [
            symbol
            for symbol in st.session_state[watchlist_key]
            if symbol in available_symbols
        ]
        symbols = st.multiselect(
            "Pick individual stocks",
            options=sorted(available_symbols),
            format_func=lambda ticker: labels.get(ticker, ticker),
            key=watchlist_key,
        )
        st.session_state["scanner_persisted_symbols"] = list(symbols)

    bse_catalog_needed = selected_universe in {
        "All listed stocks (NSE + BSE)",
        "BSE-listed stocks",
        "Portfolio holdings",
        "Pick individual stocks",
    }
    bse_data_missing = bse_catalog_needed and not _has_bse_listing(universe)
    instruments = _selected_instruments(symbols, universe) if symbols else []
    if symbols and isinstance(scanner_meta, dict):
        batch_id = str(scanner_meta.get("active_batch_id") or "")
        if batch_id:
            selected_keys = tuple(
                dict.fromkeys(
                    str(item.get("instrument_key") or item.get("key") or "")
                    .strip()
                    .upper()
                    .replace(":", "|")
                    for item in instruments
                    if str(item.get("instrument_key") or item.get("key") or "").strip()
                )
            )
            scanner_features = _session_scanner_features(
                batch_id,
                "ALL_NSE_BSE",
                selected_keys,
                scanner_meta,
                scanner_store,
            )
            scanner_snapshot = _scanner_snapshot_from_features(
                scanner_features,
                batch_id,
                scanner_meta.get("published_at"),
                scanner_meta.get("published_at_ist"),
            )
    elif symbols and not isinstance(scanner_snapshot, dict):
        try:
            scanner_snapshot = read_equity_scanner_snapshot()
        except (OSError, RuntimeError, sqlite3.Error, TimeoutError, ValueError):
            scanner_snapshot = None
    signature = _key_signature(symbols)
    pipeline_state = st.session_state.setdefault("_equity_pipeline_state", {})
    state = pipeline_state.get(prefix)
    if not isinstance(state, dict) or state.get("signature") != signature:
        prior_state = state
        state = _new_pipeline_state(signature)
        if (
            isinstance(prior_state, dict)
            and prior_state.get("gatekeeper_settings_version") == 4
        ):
            state["gatekeeper_config"] = dict(
                prior_state.get("gatekeeper_config") or {}
            )
            state["gatekeeper_settings_version"] = 4
        else:
            persisted_config = st.session_state.get("scanner_persisted_jev_config")
            if isinstance(persisted_config, dict):
                defaults = GatekeeperConfig()
                state["gatekeeper_config"] = {
                    name: persisted_config.get(name, getattr(defaults, name))
                    for name in GatekeeperConfig.__dataclass_fields__
                }
                state["gatekeeper_settings_version"] = 4
        persisted_ai_results = scanner_store.get(
            "ai_thesis_results",
            st.session_state.get("scanner_persisted_ai_thesis_results"),
        )
        if (
            scanner_store.get("pipeline_signature") == signature
            and isinstance(persisted_ai_results, dict)
        ):
            state["stage4_results"] = dict(persisted_ai_results)
        if stage0_snapshot or universe:
            _set_stage(
                state,
                0,
                "success",
                "Latest persisted Stage 0 universe is available.",
            )
        else:
            _set_stage(
                state,
                0,
                "idle",
                "Waiting for the scheduled Stage 0 catalog publication.",
            )
        pipeline_state[prefix] = state
    scanner_store["pipeline_signature"] = signature
    if state.get("stage_timestamp_source") != "TURSO":
        state["stage_updated_at"] = [None] * len(_STAGE_NAMES)
        state["stage_timestamp_source"] = "TURSO"
    state["stage0_snapshot"] = stage0_snapshot
    if isinstance(stage0_snapshot, dict):
        _record_stage_db_timestamp(
            state,
            0,
            stage0_snapshot.get(
                "universe_updated_at", stage0_snapshot.get("updated_at")
            ),
        )
    scanner_published_at = (
        str(scanner_meta.get("published_at_ist") or "")
        if isinstance(scanner_meta, dict)
        else ""
    )
    st.caption(
        "Scanner snapshot: "
        + (scanner_published_at if scanner_published_at else "No database timestamp")
    )
    if bse_data_missing:
        st.info(
            "BSE listings are not in the current published catalog. The scheduled "
            "producer will refresh Stage 0; this page does not call market-data providers."
        )
        state["bse_catalog_future"] = None
        if selected_universe != "Select stocks to scan":
            _set_stage(
                state,
                0,
                "refresh_required",
                "The published Stage 0 catalog does not yet include BSE listings.",
            )
    elif _has_bse_listing(universe):
        state["bse_catalog_future"] = None
        state["bse_catalog_refresh_failed"] = False
    _consume_stage0_future(state)
    if state.get("gatekeeper_settings_version") != 4:
        migrated_config = {
            name: getattr(GatekeeperConfig(), name)
            for name in GatekeeperConfig.__dataclass_fields__
        }
        existing_config = state.get("gatekeeper_config")
        if isinstance(existing_config, dict):
            migrated_config.update(
                {
                    name: value
                    for name, value in existing_config.items()
                    if name in migrated_config
                    and not name.startswith("enable_")
                }
            )
        state["gatekeeper_config"] = migrated_config
        state["gatekeeper_settings_version"] = 4
        state["gatekeeper_widgets_initialized"] = False
    st.session_state["scanner_persisted_jev_config"] = dict(
        state.get("gatekeeper_config") or {}
    )

    if symbols and isinstance(scanner_snapshot, dict):
        _hydrate_scanner_snapshot(
            state,
            scanner_snapshot,
            instruments,
            stage0_snapshot,
            symbols,
        )


    enrich_all_portfolio = selected_universe == "Portfolio holdings"
    counts = _stage_counts(state, instruments)
    portfolio_fallbacks = (
        _portfolio_fallback_rows(
            symbols,
            instruments,
            state.get("stage2_all_rows", []),
        )
        if enrich_all_portfolio
        else []
    )
    if (
        enrich_all_portfolio
        and state.get("stage2_attempted")
        and not isinstance(state.get("stage2_future"), Future)
        and state["statuses"][2] not in {"idle", "running", "failure"}
    ):
        counts[2] += sum(
            row.get("Recommendation") == "REJECTED"
            for row in portfolio_fallbacks
        )
    table_key = f"equity-pipeline:{prefix}:{signature}"
    table_source_rows = _visible_stage2_rows(state, selected_universe)
    if selected_universe == "Portfolio holdings":
        table_source_rows += portfolio_fallbacks
    passed_df = pd.DataFrame.from_records(
        row for row in table_source_rows if row.get("Passes_filters")
    )
    final_filtered_df = _final_filtered_dataframe(table_key, passed_df)
    active_filtered_keys = {
        str(key).strip().upper().replace(":", "|")
        for key in final_filtered_df.get(
            "Instrument_key", pd.Series(dtype=str)
        ).tolist()
        if str(key).strip()
    }
    passed_count = len(final_filtered_df)
    filtered_keys = {
        str(key).strip().upper().replace(":", "|")
        for key in final_filtered_df.get(
            "Instrument_key", pd.Series(dtype=str)
        ).tolist()
        if str(key).strip()
    }
    enriched_count = sum(
        key in state.get("stage3_results", {}) for key in filtered_keys
    )
    totals = _stage_totals(
        len(symbols),
        instruments,
        state,
        enrich_rejected=enrich_all_portfolio,
    )

    def apply_gatekeeper_change(field: str, widget_key: str) -> None:
        if state["statuses"][4] == "running" or widget_key not in st.session_state:
            return
        updated = dict(state.get("gatekeeper_config", {}))
        updated[field] = st.session_state[widget_key]
        validated = GatekeeperConfig(**updated)
        if updated == state.get("gatekeeper_config", {}):
            return
        state["gatekeeper_config"] = {
            name: getattr(validated, name)
            for name in GatekeeperConfig.__dataclass_fields__
        }
        st.session_state["scanner_persisted_jev_config"] = dict(
            state["gatekeeper_config"]
        )
        feature_records = state.get("stage2_feature_records")
        if isinstance(feature_records, list) and feature_records:
            decisions = _apply_cached_jev_rules(
                feature_records,
                validated,
                state.get("market_regime"),
                state.get("scanner_published_at_ist"),
            )
            state["stage2_decisions"] = {
                decision.instrument_key: decision for decision in decisions
            }
            stage1 = state.get("stage1_result")
            quotes = (
                stage1.get("quotes")
                if isinstance(stage1, dict)
                and isinstance(stage1.get("quotes"), dict)
                else {}
            )
            state["stage2_rows"] = _stage2_table_rows(
                [
                    decision
                    for decision in decisions
                    if decision.passed and decision.features
                ],
                instruments,
                quotes,
                validated,
            )
            state["stage2_all_rows"] = _stage2_table_rows(
                decisions,
                instruments,
                quotes,
                validated,
                include_rejected=True,
            )
            state["stage2_attempted"] = True
            state["stage3_attempted"] = True
            state["stage4_results"] = {}
            state["stage4_errors"] = {}
            state["selected_symbol"] = None
            passed_keys = {
                decision.instrument_key
                for decision in decisions
                if decision.passed and decision.features
            }
            state["statuses"][2] = "success"
            state["messages"][2] = (
                "Jev rules re-evaluated immediately from cached feature vectors."
            )
            state["statuses"][3] = (
                "success"
                if passed_keys.issubset(state.get("stage3_results", {}))
                else "refresh_required"
            )
            state["messages"][3] = (
                "Cached enrichment remains available."
                if state["statuses"][3] == "success"
                else "Newly passing rows will be enriched when visible."
            )
            _set_stage(state, 4, "idle")
            return
        state["stage2_attempted"] = False
        state["stage2_decisions"] = {}
        state["stage2_rows"] = []
        state["stage2_all_rows"] = []
        state["stage2_fundamentals"] = {}
        state["stage3_results"] = {}
        state["stage4_results"] = {}
        state["stage3_errors"] = {}
        state["stage3_progress"] = {"completed": 0, "enriched": 0, "total": 0, "current": ""}
        state["stage3_future"] = None
        state["stage3_attempted"] = False
        state["stage3_progress_events"] = None
        state["selected_symbol"] = None
        _set_stage(state, 2, "idle", "Jev rules changed; refreshing the technical screen.")
        _set_stage(state, 3, "idle")
        _set_stage(state, 4, "idle")

    def update_gatekeeper_setting(field: str, widget_key: str) -> None:
        apply_gatekeeper_change(field, widget_key)

    st.markdown(
        """
        <style>
        div[data-testid="stHorizontalBlock"]:has(
          > div[data-testid="column"] [class*="st-key-equity-pipeline-"]
        ) {
          gap:0!important;flex-wrap:nowrap!important;overflow:visible!important;
        }
        div[data-testid="stHorizontalBlock"] >
        div[data-testid="column"]:has([class*="st-key-equity-pipeline-"]) {
          min-width:0!important;max-width:none!important;overflow:visible!important;
        }
        [class*="st-key-equity-pipeline-"] button[kind="secondary"] {
          position:relative!important;isolation:isolate;
          width:100%!important;min-width:100%!important;
          min-height:2.9rem!important;
          padding:.3rem 1rem .42rem 1.05rem!important;
          overflow:hidden!important;
          background:#172235!important;color:#c5cfdd!important;
          border:1px solid #49617c!important;border-radius:0!important;
          clip-path:polygon(0 0,calc(100% - 14px) 0,100% 50%,
            calc(100% - 14px) 100%,0 100%,14px 50%)!important;
          white-space:nowrap!important;line-height:1.25!important;
          font-size:clamp(.65rem,.82vw,.78rem)!important;font-weight:500!important;
          box-shadow:inset 0 1px 0 rgba(255,255,255,.07)!important;
          transition:filter .15s ease,box-shadow .15s ease!important;
        }
        [class*="st-key-equity-pipeline-"] button[kind="secondary"] p {
          position:relative;z-index:1;
          display:flex!important;align-items:center!important;justify-content:center!important;
          gap:.34rem!important;margin:0!important;width:100%!important;
        }
        .pipeline-stage-updated {
          overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
          margin:.05rem .3rem .18rem;text-align:left;
          color:#91a2b8;font-size:.61rem;line-height:1.2;
          letter-spacing:.01em;font-variant-numeric:tabular-nums;
        }
        [class*="st-key-equity-pipeline-"] button[kind="secondary"] [data-testid="stMarkdownContainer"] {
          flex:0 0 auto!important;text-align:center!important;
        }
        [class*="st-key-equity-pipeline-"] button[kind="secondary"] svg {
          width:1.5rem!important;height:1.5rem!important;min-width:1.5rem!important;
          color:#d5e8ff!important;filter:drop-shadow(0 0 4px rgba(115,190,255,.65));
          stroke-width:2.6!important;
        }
        [class*="st-key-equity-pipeline-"] button[kind="secondary"] [data-testid="stMarkdownContainer"] {
          overflow:visible!important;
        }
        [class*="st-key-equity-pipeline-"] button[kind="secondary"] code {
          padding:.08rem .36rem!important;border:1px solid #69819b!important;
          border-radius:999px!important;background:#34465d!important;
          color:#e4e9f0!important;font-size:.66rem!important;
          font-weight:600!important;line-height:1.25!important;
          white-space:nowrap!important;
        }
        [class*="st-key-equity-pipeline-"] button[kind="secondary"]::after {
          content:"";position:absolute;z-index:0;left:1px;bottom:1px;
          height:2px;width:0;background:transparent;
        }
        [class*="st-key-equity-pipeline-"] button[kind="secondary"]:hover {
          filter:brightness(1.13);
        }
        [class*="st-key-equity-pipeline-2-"] button[kind="secondary"] {
          padding-right:2rem!important;
        }
        [class*="st-key-equity-pipeline-0-"] button[kind="secondary"] {
          clip-path:polygon(0 0,calc(100% - 14px) 0,100% 50%,
            calc(100% - 14px) 100%,0 100%)!important;
          border-radius:6px 0 0 6px!important;
        }
        [class*="st-key-equity-pipeline-4-"] button[kind="secondary"] {
          clip-path:polygon(0 0,100% 0,100% 100%,0 100%,14px 50%)!important;
          border-radius:0 6px 6px 0!important;
        }
        [class*="st-key-equity-pipeline-"][class*="-success"] button[kind="secondary"] {
          background:#162b32!important;border-color:#4b8190!important;color:#f0f8f6!important;
        }
        [class*="st-key-equity-pipeline-"][class*="-success"] button[kind="secondary"] svg {
          color:#73e7a3!important;filter:drop-shadow(0 0 5px rgba(50,205,115,.75));
        }
        [class*="st-key-equity-pipeline-"][class*="-success"] button[kind="secondary"]::after {
          width:76%;background:#32ad73;
        }
        [class*="st-key-equity-pipeline-"][class*="-failure"] button[kind="secondary"] {
          background:#40262e!important;border-color:#e56770!important;color:#ffd9dc!important;
        }
        [class*="st-key-equity-pipeline-"][class*="-failure"] button[kind="secondary"] svg {
          color:#ff8991!important;filter:drop-shadow(0 0 5px rgba(227,79,89,.75));
        }
        [class*="st-key-equity-pipeline-"][class*="-failure"] button[kind="secondary"]::after {
          width:76%;background:#e34f59;
        }
        [class*="st-key-equity-pipeline-"][class*="-refresh_required"] button[kind="secondary"],
        [class*="st-key-equity-pipeline-"][class*="-running"] button[kind="secondary"] {
          background:#102e52!important;border-color:#45aaff!important;color:#fff!important;
          box-shadow:0 0 8px rgba(38,151,255,.3)!important;
        }
        [class*="st-key-equity-pipeline-"][class*="-refresh_required"] button[kind="secondary"] svg,
        [class*="st-key-equity-pipeline-"][class*="-running"] button[kind="secondary"] svg {
          color:#79caff!important;filter:drop-shadow(0 0 6px rgba(38,151,255,.8));
        }
        [class*="st-key-equity-pipeline-"][class*="-refresh_required"] button[kind="secondary"]::after {
          width:76%;background:#45aaff;
        }
        [class*="st-key-equity-pipeline-"] button[kind="tertiary"] {
          position:absolute!important;top:50%!important;right:1.1rem!important;
          transform:translateY(-50%)!important;z-index:3;
          width:1.45rem!important;height:1.45rem!important;min-height:1.45rem!important;
          padding:0!important;border:1px solid rgba(123,195,255,.55)!important;
          border-radius:50%!important;clip-path:none!important;overflow:visible!important;
          background:#173653!important;color:#fff!important;
          box-shadow:0 0 4px rgba(70,170,255,.25)!important;
          cursor:pointer!important;pointer-events:auto!important;
        }
        [class*="st-key-equity-pipeline-"] button[kind="tertiary"]:hover {
          background:#20527b!important;box-shadow:0 0 8px rgba(70,170,255,.55)!important;
        }
        [class*="st-key-equity-pipeline-"] button[kind="tertiary"]:focus-visible {
          outline:2px solid #fff!important;outline-offset:2px!important;
        }
        [class*="st-key-equity-pipeline-"] button[kind="tertiary"] svg {
          width:1rem!important;height:1rem!important;min-width:1rem!important;
          color:#fff!important;stroke-width:2.7!important;
          filter:drop-shadow(0 0 3px rgba(120,200,255,.8));
        }
        [class*="st-key-equity-pipeline-"] button:disabled {
          opacity:1!important;cursor:default!important;
        }
        [class*="st-key-equity-pipeline-"] [data-testid="stPopover"] {
          position:absolute!important;top:0!important;right:1.1rem!important;z-index:30;
          pointer-events:auto!important;
        }
        [class*="st-key-equity-pipeline-"] {
          position:relative!important;z-index:1;overflow:visible!important;
        }
        [class*="st-key-equity-pipeline-"]:focus-within {
          z-index:30!important;
        }
        [class*="st-key-equity-pipeline-2-"]:focus-within,
        [class*="st-key-equity-pipeline-2-"]:has([data-testid="stPopoverBody"]) {
          z-index:40!important;
        }
        [data-testid="stPopoverBody"] {
          z-index:50!important;
        }
        .jev-rule-label {
          display:flex;align-items:center;gap:.4rem;min-height:2rem;
        }
        .jev-info-icon {
          display:inline-flex;align-items:center;justify-content:center;
          width:1rem;height:1rem;flex:0 0 1rem;border:1px solid #71829a;
          border-radius:50%;color:#c6d6e8;font-size:.68rem;font-weight:700;
          line-height:1;cursor:help;
        }
        .jev-info-icon:focus-visible {
          outline:2px solid #fff;outline-offset:2px;
        }
        [class*="st-key-equity-pipeline-"] button[kind]:focus-visible {
          outline:2px solid #fff!important;outline-offset:2px!important;
        }
        @media(max-width:700px) {
          div[data-testid="stHorizontalBlock"]:has(
            > div[data-testid="column"] [class*="st-key-equity-pipeline-"]
          ) {
            max-width:100%!important;overflow-x:auto!important;overflow-y:hidden!important;
            padding-bottom:.25rem!important;
          }
          div[data-testid="stHorizontalBlock"] >
          div[data-testid="column"]:has([class*="st-key-equity-pipeline-"]) {
            flex:0 0 auto!important;
          }
          div[data-testid="stHorizontalBlock"] >
          div[data-testid="column"]:has([class*="st-key-equity-pipeline-"]):nth-child(1),
          div[data-testid="stHorizontalBlock"] >
          div[data-testid="column"]:has([class*="st-key-equity-pipeline-"]):nth-child(2),
          div[data-testid="stHorizontalBlock"] >
          div[data-testid="column"]:has([class*="st-key-equity-pipeline-"]):nth-child(4),
          div[data-testid="stHorizontalBlock"] >
          div[data-testid="column"]:has([class*="st-key-equity-pipeline-"]):nth-child(5) {
            width:9.5rem!important;min-width:9.5rem!important;
          }
          div[data-testid="stHorizontalBlock"] >
          div[data-testid="column"]:has([class*="st-key-equity-pipeline-"]):nth-child(3) {
            width:13rem!important;min-width:13rem!important;
          }
          [class*="st-key-equity-pipeline-"] button[kind="secondary"] {
            min-height:2.75rem!important;padding:.25rem .82rem .36rem .9rem!important;
            font-size:.66rem!important;
          }
          [class*="st-key-equity-pipeline-"] button[kind="secondary"] [data-testid="stMarkdownContainer"] {
            overflow:visible!important;
          }
          [class*="st-key-equity-pipeline-"] button[kind="secondary"] code {
            font-size:.58rem!important;padding:.06rem .26rem!important;
          }
          .pipeline-stage-updated {font-size:.57rem;margin:.1rem .1rem .2rem;}
          [class*="st-key-equity-pipeline-2-"] button[kind="secondary"] {
            padding-right:1.6rem!important;
          }
          [class*="st-key-equity-pipeline-"] button[kind="tertiary"] {
            top:50%!important;right:.8rem!important;
            width:1.3rem!important;height:1.3rem!important;min-height:1.3rem!important;
            transform:translateY(-50%)!important;
          }
          [class*="st-key-equity-pipeline-"] button[kind="secondary"] svg {
            width:1.35rem!important;height:1.35rem!important;min-width:1.35rem!important;
          }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    config_defaults = GatekeeperConfig(**state["gatekeeper_config"])
    for field in GatekeeperConfig.__dataclass_fields__:
        widget_key = (
            f"{prefix}_jev_v5_enabled_{field.removeprefix('enable_')}"
            if field.startswith("enable_")
            else f"{prefix}_jev_v2_{field}"
        )
        st.session_state[widget_key] = getattr(config_defaults, field)
    state["gatekeeper_widgets_initialized"] = True
    stage_icons = (
        ":material/query_stats:",
        ":material/ecg_heart:",
        ":material/candlestick_chart:",
        ":material/database:",
        ":material/neurology:",
    )
    clicks = []
    stage_buttons = st.columns([1, 1, 1.4, 1, 1], gap=None)
    for index, (column, stage_name) in enumerate(zip(stage_buttons, _STAGE_NAMES)):
        status = _stage_display_status(state, index)
        container_key = f"equity-pipeline-{index}-{status}"
        with column:
            with st.container(key=container_key):
                st.markdown(
                    '<div class="pipeline-stage-updated" title="Last updated in '
                    'India Standard Time">'
                    f"{escape(_stage_updated_label(state, index))}</div>",
                    unsafe_allow_html=True,
                )
                if index == 2:
                    count_label = _technical_count_label(
                        state,
                        counts[index],
                        totals[index],
                    )
                elif index == 3:
                    count_label = f"{enriched_count}/{passed_count}"
                else:
                    count_label = f"{counts[index]}/{totals[index]}"
                button_label = (
                    f"AI Thesis ({passed_count})"
                    if index == 4
                    else f"{stage_name}   `{count_label}`"
                )
                clicks.append(
                    st.button(
                        button_label,
                        key=f"equity_pipeline_{prefix}_stage_{index}",
                        type="secondary",
                        icon=stage_icons[index],
                        help=(
                            f"Run Stage 4 Gemini AI analysis on all {passed_count} "
                            "passed stocks to rank high-confidence picks for cart checkout."
                            if index == 4
                            else _STAGE_DESCRIPTIONS[index]
                        ),
                        disabled=(
                            index < 4
                            or status == "running"
                            or (index == 4 and passed_count == 0)
                        ),
                        use_container_width=True,
                    )
                )
                if index == 2:
                    with st.popover(
                        "",
                        help=_stage2_editor_help(state),
                        icon=":material/edit:",
                        type="tertiary",
                        width=720,
                        disabled=_stage2_editor_disabled(state),
                    ):
                        config_defaults = GatekeeperConfig(
                            **state.get("gatekeeper_config", {})
                        )
                        st.caption(
                            "Enabled rules use the shown threshold. Changes apply "
                            "automatically; the current enrichment run is not interrupted."
                        )
                        rule_controls = (
                            (
                                "min_last_price",
                                "Min price (₹)",
                                "enable_min_last_price",
                                "Reject stocks priced below this value.",
                            ),
                            (
                                "max_spread_pct",
                                "Max spread (%)",
                                "enable_max_spread_pct",
                                "Reject stocks whose bid/ask spread exceeds this percentage.",
                            ),
                            (
                                "min_daily_volume",
                                "Min daily volume",
                                "enable_min_daily_volume",
                                "Reject stocks with lower daily trading volume.",
                            ),
                            (
                                "min_adx_trend",
                                "Min ADX trend",
                                "enable_min_adx_trend",
                                "Require at least this ADX value for trend strength.",
                            ),
                            (
                                "max_choppiness_index",
                                "Max choppiness",
                                "enable_max_choppiness_index",
                                "Reject stocks with a choppiness index above this value.",
                            ),
                            (
                                "min_piotroski_score",
                                "Min Piotroski score",
                                "enable_min_piotroski_score",
                                "Require this minimum Piotroski F-score (0–9).",
                            ),
                            (
                                "min_altman_z_score",
                                "Min Altman Z-score",
                                "enable_min_altman_z_score",
                                "Require this minimum Altman Z-score.",
                            ),
                            (
                                "max_promoter_pledge_pct",
                                "Max pledge (%)",
                                "enable_max_promoter_pledge_pct",
                                "Reject stocks with promoter pledge above this percentage.",
                            ),
                        )
                        rule_columns = st.columns(2)
                        for rule_index, (
                            field_name,
                            label,
                            enabled_field,
                            description,
                        ) in enumerate(rule_controls):
                            widget_key = f"{prefix}_jev_v2_{field_name}"
                            enabled_key = (
                                f"{prefix}_jev_v5_enabled_"
                                f"{enabled_field.removeprefix('enable_')}"
                            )
                            if widget_key not in st.session_state:
                                st.session_state[widget_key] = getattr(
                                    config_defaults, field_name
                                )
                            if enabled_key not in st.session_state:
                                st.session_state[enabled_key] = getattr(
                                    config_defaults, enabled_field
                                )
                            integer_field = field_name in {
                                "min_piotroski_score",
                                "min_daily_volume",
                            }
                            with rule_columns[rule_index % len(rule_columns)]:
                                with st.container(border=True):
                                    control_columns = st.columns(
                                        [1.5, 0.65, 1.0],
                                        vertical_alignment="center",
                                        gap="small",
                                    )
                                    with control_columns[0]:
                                        st.markdown(
                                            f'<div class="jev-rule-label">'
                                            f"<strong>{escape(label)}</strong>"
                                            f'<span class="jev-info-icon" tabindex="0" '
                                            f'role="img" aria-label="Info: '
                                            f'{escape(description, quote=True)}" '
                                            f'title="{escape(description, quote=True)}">i</span>'
                                            f"</div>",
                                            unsafe_allow_html=True,
                                        )
                                    with control_columns[1]:
                                        st.toggle(
                                            "On",
                                            key=enabled_key,
                                            on_change=update_gatekeeper_setting,
                                            args=(enabled_field, enabled_key),
                                            help=description,
                                        )
                                    with control_columns[2]:
                                        st.number_input(
                                            "Threshold",
                                            key=widget_key,
                                            on_change=update_gatekeeper_setting,
                                            args=(field_name, widget_key),
                                            min_value=0 if integer_field else 0.0,
                                            step=1 if integer_field else 0.1,
                                            label_visibility="collapsed",
                                            help=description,
                                            disabled=not st.session_state[enabled_key],
                                        )
                        history_key = f"{prefix}_jev_v2_min_history_bars"
                        if history_key not in st.session_state:
                            st.session_state[history_key] = (
                                config_defaults.min_history_bars
                            )
                        with st.container(border=True):
                            history_columns = st.columns(
                                [1.5, 0.65, 1.0],
                                vertical_alignment="center",
                                gap="small",
                            )
                            with history_columns[0]:
                                st.markdown(
                                    '<div class="jev-rule-label">'
                                    "<strong>Required history bars</strong>"
                                    '<span class="jev-info-icon" tabindex="0" '
                                    'role="img" aria-label="Info: Minimum daily candle '
                                    'history needed for technical calculations; this is '
                                    'not a Jev rejection rule." '
                                    'title="Minimum daily candle history needed for '
                                    'technical calculations; this is not a Jev '
                                    'rejection rule.">i</span>'
                                    "</div>",
                                    unsafe_allow_html=True,
                                )
                            with history_columns[1]:
                                st.caption("Data quality")
                            with history_columns[2]:
                                st.number_input(
                                    "Required history bars",
                                    key=history_key,
                                    min_value=50,
                                    step=10,
                                    on_change=update_gatekeeper_setting,
                                    args=("min_history_bars", history_key),
                                    label_visibility="collapsed",
                                    help=(
                                        "Minimum daily candle history needed for "
                                        "technical calculations; this is not a Jev "
                                        "rejection rule."
                                    ),
                                )
                        st.divider()
                        st.markdown("**Automatic investment classification**")
                        st.caption(
                            "These investment rules run automatically and stay "
                            "independent from Jev's technical/trading gate; they "
                            "do not add manual toggles."
                        )
                        investment_columns = st.columns(2)
                        with investment_columns[0]:
                            with st.container(border=True):
                                st.markdown(
                                    "**Short-term · 3–12 months**\n\n"
                                    "- Price above DMA 200\n"
                                    "- YoY sales / PAT / operating-profit growth: "
                                    "≥12% / ≥15% / ≥10%\n"
                                    "- PEG: >0 and ≤1.5; otherwise forward P/E ≤25 "
                                    "when PAT growth is >20%\n"
                                    "- Daily turnover ≥₹1 crore; promoter pledge ≤15%"
                                )
                        with investment_columns[1]:
                            with st.container(border=True):
                                st.markdown(
                                    "**Long-term · 3+ years**\n\n"
                                    "- 3-year sales / profit CAGR: ≥10% / ≥12%\n"
                                    "- Lenders: ROA ≥1.2%, net NPA ≤1.2%, CAR ≥15%; "
                                    "skip debt/equity, OCF/PAT, Altman and Piotroski\n"
                                    "- Other industries: ROCE (or ROE) ≥15%, "
                                    "debt/equity ≤0.6, 3-year OCF/PAT ≥0.8\n"
                                    "- Pledge ≤5%; P/B or P/E ≤120% of its 5-year median"
                                )
                        st.caption(
                            "A horizon passes when at least 80% of its available "
                            "checks pass. Missing metrics are excluded and shown "
                            "as a partial-data warning."
                        )

    stage1_result = state.get("stage1_result")
    quotes = (
        stage1_result.get("quotes")
        if isinstance(stage1_result, dict)
        and isinstance(stage1_result.get("quotes"), dict)
        else {}
    )
    _consume_stage4_future(state)
    if clicks[4]:
        stage1_fetched_at = (
            stage1_result.get("fetched_at")
            if isinstance(stage1_result, dict)
            else None
        )
        _hydrate_stage3_cache_for_keys(state, active_filtered_keys)
        _start_stage4_batch(
            state,
            instruments,
            state.get("stage0_snapshot"),
            quotes,
            stage1_fetched_at,
            instrument_keys=active_filtered_keys,
        )
        _consume_stage4_future(state)

    market_regime = _nifty_market_regime(stage0_snapshot)
    if not isinstance(scanner_meta, dict):
        st.info(
            "The producer has not published an equity scanner snapshot yet. "
            "Results will appear after the scheduled Turso pipeline completes."
        )
    elif isinstance(scanner_snapshot, dict):
        age_seconds = max(
            0.0, time.time() - float(scanner_snapshot.get("published_at") or 0)
        )
        st.caption(
            "Cache-first equity snapshot · "
            f"{int(scanner_snapshot.get('row_count') or 0):,} listings · "
            f"batch {str(scanner_snapshot.get('batch_id') or '')[:10]} · "
            f"published {_ist_label(scanner_snapshot.get('published_at'))}"
        )
        if age_seconds > 24 * 60 * 60:
            st.info(
                "Showing the last complete Turso batch while the scheduled "
                "producer refreshes the NSE/BSE snapshot."
            )
    else:
        st.info("Select a stock universe to load its cached scanner results.")
    for index, message in enumerate(state["messages"]):
        if message:
            if state["statuses"][index] == "failure":
                st.error(f"{_STAGE_NAMES[index]}: {message}")
            elif state["statuses"][index] == "refresh_required":
                if not (
                    index == 2
                    and state.get("stage2_provisional_status") is not None
                ):
                    st.info(f"{_STAGE_NAMES[index]}: {message}")
    if state.get("stage2_fundamentals_error"):
        st.info(
            "Background fundamentals refresh failed; showing any cached values. "
            f"{state['stage2_fundamentals_error']}"
        )
    if (
        symbols
        and state.get("stage2_attempted")
        and passed_df.empty
        and GatekeeperConfig(**state.get("gatekeeper_config", {})).enable_max_spread_pct
    ):
        feature_records = state.get("stage2_feature_records")
        if isinstance(feature_records, list) and feature_records:
            missing_spreads = _unusable_spread_count(feature_records)
            if missing_spreads:
                if not should_skip_off_market_spread_gate(
                    pd.DataFrame.from_records(feature_records),
                    state.get("scanner_published_at_ist"),
                ):
                    st.warning(
                        "No stocks passed the current Jev rules. "
                        f"{missing_spreads}/{len(feature_records)} selected listings "
                        "have no valid bid/ask spread in this snapshot, so the enabled "
                        "max-spread rule cannot verify them."
                    )
    feature_records = state.get("stage2_feature_records")
    if (
        isinstance(feature_records, list)
        and feature_records
        and GatekeeperConfig(**state.get("gatekeeper_config", {})).enable_max_spread_pct
        and should_skip_off_market_spread_gate(
            pd.DataFrame.from_records(feature_records),
            state.get("scanner_published_at_ist"),
        )
    ):
        st.info(
            "Max bid-ask spread auto-skipped "
            "(no live market depth in off-market snapshot)"
        )

    if symbols:
        nifty_price = market_regime["nifty_price"]
        nifty_dma_200 = market_regime["nifty_dma_200"]
        if nifty_price is not None and nifty_dma_200 is not None:
            if nifty_price <= nifty_dma_200:
                st.warning("Bear Market Regime: Stagger Entries")
        else:
            st.info(
                "Nifty 50 200-DMA is unavailable; short-term investment "
                "classifications are held back until benchmark data is available."
            )

    visible_rows = _visible_stage2_rows(state, selected_universe)
    if selected_universe == "Portfolio holdings":
        visible_rows += portfolio_fallbacks
    rows = _pipeline_details_for_rows(
        visible_rows,
        state,
        instruments,
        stage0_snapshot.get("macro")
        if isinstance(stage0_snapshot, dict)
        and isinstance(stage0_snapshot.get("macro"), dict)
        else None,
    )
    payload, config = build_scan_table_payload(rows, labels)
    config["columns"] = [
        ["stock", "STOCK", 0],
        ["signal", "VERDICT", 0],
        ["investment_tag", "HORIZON", 0],
        ["strength", "TECH SCORE", 0],
        ["fund_grade", "FUND. GRADE", 0],
        ["price", "PRICE", 1],
        ["chg", "1D %", 1],
        ["m1", "1M %", 1],
        ["m3", "3M %", 1],
        ["vol", "REL VOL", 1],
        ["rsi", "RSI 14", 1],
        ["gate_why", "GATE WHY", 0],
        ["ai_confidence", "AI THESIS", 1],
    ]
    config["defaultSort"] = {"key": "signal", "dir": -1}
    config["showFilters"] = False
    config["showColumnFilters"] = True
    config["showPresets"] = True
    config["showCart"] = False
    persisted_table_state = st.session_state.get("scanner_persisted_table_state")
    persisted_table_state = (
        dict(persisted_table_state)
        if isinstance(persisted_table_state, dict)
        else {}
    )
    saved_filters = st.session_state.get("scanner_persisted_column_filters")
    if isinstance(saved_filters, dict):
        persisted_table_state.update(saved_filters)
    if "scanner_persisted_sort_column" in st.session_state:
        persisted_table_state["key"] = st.session_state[
            "scanner_persisted_sort_column"
        ]
    if "scanner_persisted_sort_direction" in st.session_state:
        persisted_table_state["dir"] = st.session_state[
            "scanner_persisted_sort_direction"
        ]
    if "scanner_persisted_page_size" in st.session_state:
        persisted_table_state["size"] = st.session_state[
            "scanner_persisted_page_size"
        ]
    if "scanner_persisted_page_number" in st.session_state:
        persisted_table_state["page"] = st.session_state[
            "scanner_persisted_page_number"
        ]
    if "preset" in persisted_table_state:
        persisted_table_state["preset"] = st.session_state.get(
            "scanner_persisted_quick_filter",
            persisted_table_state["preset"],
        )
    persisted_table_state["selectedKeys"] = st.session_state.get(
        "scanner_persisted_selected_stocks",
        persisted_table_state.get("selectedKeys", []),
    )
    config["persistedState"] = persisted_table_state
    config["pageSize"] = persisted_table_state.get("size", 10)
    config["tableKey"] = table_key

    shortlist = _stage4_ranked_shortlist(state)
    shortlist = [
        item
        for item in shortlist
        if str(item.get("instrument_key") or "")
        .strip()
        .upper()
        .replace(":", "|")
        in active_filtered_keys
    ]
    if shortlist:
        st.subheader("AI Recommended Picks")
        shortlist_display = [
            {
                "Ticker": item["ticker"],
                "Horizon": item["horizon"],
                "Confidence": f"{item['confidence']} · {item['confidence_score']:.0%}",
                "Signal": item["stance"],
                "Entry": item["entry"],
                "Stop": item["stop"],
                "Target": item["target"],
                "Thesis": item["summary"],
            }
            for item in shortlist
        ]
        st.dataframe(
            shortlist_display,
            hide_index=True,
            use_container_width=True,
        )
        ticker_to_key = {
            item["ticker"]: item["instrument_key"] for item in shortlist
        }
        ai_cart_key = f"equity_pipeline_{prefix}_ai_cart_selection"
        if ai_cart_key not in st.session_state:
            st.session_state[ai_cart_key] = [
                ticker
                for ticker in st.session_state.get(
                    "scanner_persisted_ai_cart_selection", []
                )
                if ticker in ticker_to_key
            ]
        selected_tickers = st.multiselect(
            "Select shortlist stocks to add to your cart",
            options=list(ticker_to_key),
            key=ai_cart_key,
        )
        st.session_state["scanner_persisted_ai_cart_selection"] = list(
            selected_tickers
        )
        high_confidence = [
            item
            for item in shortlist
            if item["confidence"] == "HIGH"
            and item["stance"] in {"BUY", "STRONG_BUY"}
        ]
        action_columns = st.columns(2)
        with action_columns[0]:
            if st.button(
                "Add Selected Picks to Cart",
                key=f"equity_pipeline_{prefix}_ai_add_selected",
                disabled=not selected_tickers,
            ):
                selected_keys = {
                    ticker_to_key[ticker]
                    for ticker in selected_tickers
                    if ticker in ticker_to_key
                }
                added, skipped = _add_instrument_keys_to_cart(
                    payload, selected_keys, config
                )
                st.success(f"Added {added} pick(s) to the checkout cart; {skipped} already present.")
        with action_columns[1]:
            if st.button(
                f"Add High-Confidence Picks to Cart ({len(high_confidence)})",
                key=f"equity_pipeline_{prefix}_ai_add_high_confidence",
                disabled=not high_confidence,
            ):
                high_keys = {item["instrument_key"] for item in high_confidence}
                added, skipped = _add_instrument_keys_to_cart(
                    payload, high_keys, config
                )
                st.success(f"Added {added} high-confidence pick(s) to the checkout cart; {skipped} already present.")

    def refresh_scanner_snapshot() -> None:
        scanner_store["refresh_nonce"] = int(
            scanner_store.get("refresh_nonce") or 0
        ) + 1
        for key in ("active_batch_id", "features_df", "instrument_keys", "enrichment_map"):
            scanner_store.pop(key, None)

    show_scan_table(
        payload,
        config,
        on_refresh=refresh_scanner_snapshot,
        on_select_stock=lambda: _on_table_select(table_key, state),
        on_visible_rows=lambda: None,
        on_persisted_state=lambda: None,
    )
    scanner_store["enrichment_map"] = dict(
        state.get("stage3_results") or {}
    )
    scanner_store["ai_thesis_results"] = dict(
        state.get("stage4_results") or {}
    )
    st.session_state["scanner_persisted_ai_thesis_results"] = dict(
        state.get("stage4_results") or {}
    )
    component_state = st.session_state.get(table_key)
    if isinstance(component_state, dict):
        table_state = component_state.get("persisted_state")
        if isinstance(table_state, str):
            try:
                table_state = json.loads(table_state)
            except json.JSONDecodeError:
                table_state = None
        if isinstance(table_state, dict):
            st.session_state["scanner_persisted_table_state"] = table_state
            st.session_state["scanner_persisted_quick_filter"] = table_state.get(
                "preset", "passed"
            )
            st.session_state["scanner_persisted_column_filters"] = {
                key: table_state[key]
                for key in ("f", "ranges", "extra")
                if key in table_state
            }
            st.session_state["scanner_persisted_sort_column"] = table_state.get(
                "key", "signal"
            )
            st.session_state["scanner_persisted_sort_direction"] = table_state.get(
                "dir", -1
            )
            st.session_state["scanner_persisted_page_size"] = table_state.get(
                "size", 10
            )
            st.session_state["scanner_persisted_page_number"] = table_state.get(
                "page", 1
            )
            st.session_state["scanner_persisted_selected_stocks"] = (
                table_state.get("selectedKeys", [])
            )
            scanner_store["pipeline_signature"] = signature
            scanner_store["ai_thesis_results"] = dict(
                state.get("stage4_results") or {}
            )
            st.session_state["scanner_persisted_ai_thesis_results"] = dict(
                state.get("stage4_results") or {}
            )


def render_equity_pipeline(
    *,
    scope: str,
    suggested_symbols: list[str] | None = None,
) -> None:
    """Render the scanner without a recurring timer-driven rerun."""
    _render_equity_pipeline(scope=scope, suggested_symbols=suggested_symbols)
