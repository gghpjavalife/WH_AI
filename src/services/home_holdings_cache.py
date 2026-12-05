"""Read-only scanner feature matching for the current broker session's holdings."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Mapping, Sequence
from typing import Any

import pandas as pd
import streamlit as st

from core.config import configured_value
from core.logging import log_failure
from services.cloud import execute_turso_query, turso_is_configured
from services.stage_cache import (
    _timestamp_from_db,
    backfill_equity_scanner_feature_data,
    merge_equity_stock_enrichment,
    read_equity_scanner_meta,
    read_equity_stock_enrichment_records,
)
from services.stage3_lazy_enrichment import _cache_key

def _normalized_key(value: Any) -> str:
    return str(value or "").strip().upper().replace(":", "|")


def _holding_identity(
    holding: Mapping[str, Any], broker: str = ""
) -> dict[str, str] | None:
    raw_instrument_key = _normalized_key(
        holding.get("Instrument_Key") or holding.get("instrument_key")
    )
    instrument_key = raw_instrument_key
    if broker.casefold() == "upstox":
        if instrument_key and not instrument_key.startswith(("NSE_EQ|", "BSE_EQ|")):
            return None
    elif instrument_key:
        if instrument_key.startswith(("NSE_FO|", "BSE_FO|")):
            return None
        instrument_key = ""
    ticker = str(
        holding.get("Ticker") or holding.get("ticker") or holding.get("symbol") or ""
    ).strip().upper()
    ticker = ticker.removesuffix("-EQ").removesuffix(".NS").removesuffix(".BO")
    isin = str(holding.get("ISIN") or holding.get("isin") or "").strip().upper()
    exchange = str(holding.get("Exchange") or holding.get("exchange") or "").strip().upper()
    if instrument_key:
        exchange = "BSE" if instrument_key.startswith("BSE_EQ|") else "NSE"
    elif not exchange and str(holding.get("Ticker") or "").strip().upper().endswith(".BO"):
        exchange = "BSE"
    elif not exchange and broker.casefold() in {"zerodha", "angel one", "dhan"}:
        exchange = "NSE"
    if exchange not in {"NSE", "BSE"}:
        exchange = ""
    if not instrument_key and not isin and (not ticker or not exchange):
        return None
    identity = instrument_key or (
        f"ISIN:{isin}:{exchange}" if isin else f"{exchange}:{ticker}"
    )
    return {
        "identity": identity,
        "instrument_key": instrument_key,
        "isin": isin,
        "ticker": ticker,
        "exchange": exchange,
    }


def holding_cache_key(holding: Mapping[str, Any], broker: str = "") -> str | None:
    """Return a session-local lookup key for a normalized broker holding."""
    identity = _holding_identity(holding, broker)
    return identity["identity"] if identity else None


def _feature_isin(payload: Mapping[str, Any]) -> str:
    instrument = payload.get("instrument")
    if not isinstance(instrument, Mapping):
        return ""
    return str(instrument.get("isin") or instrument.get("ISIN") or "").strip().upper()


def _feature_identity(row: Mapping[str, Any]) -> dict[str, str] | None:
    payload = row.get("row_payload")
    payload = payload if isinstance(payload, Mapping) else {}
    instrument_key = _normalized_key(row.get("instrument_key"))
    ticker = str(row.get("ticker") or "").strip().upper()
    ticker = ticker.removesuffix("-EQ").removesuffix(".NS").removesuffix(".BO")
    exchange = str(row.get("exchange") or "").strip().upper()
    return {
        "identity": instrument_key,
        "instrument_key": instrument_key,
        "isin": _feature_isin(payload),
        "ticker": ticker,
        "exchange": exchange,
    }


def _matching_feature(
    holding: Mapping[str, str],
    candidates: Sequence[dict[str, Any]],
    broker: str,
) -> dict[str, Any] | None:
    if broker.casefold() == "upstox":
        if not holding["instrument_key"]:
            return None
        return next(
            (
                row
                for row in candidates
                if _feature_identity(row)["instrument_key"] == holding["instrument_key"]
            ),
            None,
        )
    if holding["isin"]:
        by_isin = [
            row for row in candidates
            if _feature_identity(row)["isin"] == holding["isin"]
        ]
        if by_isin:
            return next(
                (row for row in by_isin if _feature_identity(row)["exchange"] == holding["exchange"]),
                by_isin[0],
            )
    if holding["ticker"] and holding["exchange"]:
        return next(
            (
                row
                for row in candidates
                if _feature_identity(row)["ticker"] == holding["ticker"]
                and _feature_identity(row)["exchange"] == holding["exchange"]
            ),
            None,
        )
    return None


def _active_batch_id() -> str | None:
    if not turso_is_configured():
        return None
    meta = read_equity_scanner_meta("ALL_NSE_BSE")
    if not isinstance(meta, dict):
        return None
    batch_id = str(meta.get("active_batch_id") or "").strip()
    return batch_id or None


def _query_feature_rows(
    batch_id: str, identities: Sequence[dict[str, str]]
) -> list[dict[str, Any]]:
    keys = sorted({item["instrument_key"] for item in identities if item["instrument_key"]})
    tickers = sorted({item["ticker"] for item in identities if item["ticker"]})
    isins = sorted({item["isin"] for item in identities if item["isin"]})
    clauses: list[str] = []
    arguments: list[Any] = [batch_id, "ALL_NSE_BSE"]
    if keys:
        clauses.append("instrument_key IN (" + ",".join("?" for _ in keys) + ")")
        arguments.extend(keys)
    if tickers:
        clauses.append("ticker IN (" + ",".join("?" for _ in tickers) + ")")
        arguments.extend(tickers)
    if isins:
        clauses.append(
            "upper(coalesce(json_extract(row_payload_json, '$.instrument.isin'), "
            "json_extract(row_payload_json, '$.instrument.ISIN'), '')) IN ("
            + ",".join("?" for _ in isins)
            + ")"
        )
        arguments.extend(isins)
    if not clauses:
        return []
    statement = (
        "SELECT instrument_key, ticker, exchange, sector, is_fno, row_payload_json, ltp, change_pct, "
        "spread_pct, volume, turnover_20d, adx_14, choppiness_14, piotroski_f, "
        "altman_z, promoter_pledge_pct, positive_checks, horizon_tag, "
        "return_1d_pct, return_1m_pct, return_3m_pct, is_locked, "
        "updated_at "
        "FROM equity_scanner_features WHERE batch_id = ? AND universe_key = ? AND ("
        + " OR ".join(clauses)
        + ")"
    )
    rows = execute_turso_query(statement, tuple(arguments))
    output = []
    for source in rows:
        row = dict(source)
        try:
            payload = json.loads(row.pop("row_payload_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            payload = {}
        row["row_payload"] = payload if isinstance(payload, dict) else {}
        output.append(row)
    return output


def _load_enrichment(rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    analytics_token = str(configured_value("UPSTOX_ANALYTICS_TOKEN", "") or "").strip()
    keys = set()
    lookup: dict[str, str] = {}
    for row in rows:
        feature = _feature_identity(row)
        if feature is None or not feature["instrument_key"]:
            continue
        symbol = str(row.get("ticker") or "").strip().upper()
        exchange = feature["exchange"] or "NSE"
        cache_key = _cache_key(
            feature["instrument_key"], symbol, exchange, analytics_token
        )
        keys.add(cache_key)
        lookup[cache_key] = feature["instrument_key"]
    if not keys:
        return {}
    records = []
    ordered_keys = sorted(keys)
    for start in range(0, len(ordered_keys), 400):
        batch = ordered_keys[start : start + 400]
        statement = (
            "SELECT enrichment_key, enrichment_json, fetched_at "
            "FROM equity_stock_enrichment WHERE enrichment_key IN ("
            + ",".join("?" for _ in batch)
            + ")"
        )
        records.extend(execute_turso_query(statement, tuple(batch)))
    output = {}
    now = time.time()
    for record in records:
        try:
            fetched_at = _timestamp_from_db(record.get("fetched_at"))
            payload = json.loads(record.get("enrichment_json") or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not math.isfinite(fetched_at) or now - fetched_at < 0 or not isinstance(
            payload, dict
        ):
            continue
        instrument_key = lookup.get(str(record.get("enrichment_key")))
        if instrument_key:
            output[instrument_key] = {
                **payload,
                "fetched_at": fetched_at,
            }
    return output


@st.cache_data(ttl=300, show_spinner=False)
def load_scanner_features_for_holdings(
    holdings: list[dict[str, Any]],
    *,
    active_batch_id: str | None = None,
    broker: str = "",
) -> dict[str, dict[str, Any]]:
    """Match only current holdings against one published Turso feature batch."""
    if not holdings or not turso_is_configured():
        return {}
    batch_id = active_batch_id or _active_batch_id()
    if not batch_id:
        return {}
    normalized = [
        identity
        for item in holdings
        if isinstance(item, Mapping)
        and (identity := _holding_identity(item, broker)) is not None
    ]
    if not normalized:
        return {}
    try:
        candidates = _query_feature_rows(batch_id, normalized)
    except Exception as error:
        log_failure("Home holdings scanner cache read", error)
        return {}
    candidates = backfill_equity_scanner_feature_data(candidates)
    candidates = merge_equity_stock_enrichment(
        candidates, read_equity_stock_enrichment_records()
    )
    missing_enrichment = [
        row
        for row in candidates
        if not isinstance(
            (row.get("row_payload") or {}).get("enrichment")
            if isinstance(row.get("row_payload"), dict)
            else None,
            dict,
        )
    ]
    try:
        enrichments = _load_enrichment(missing_enrichment)
    except Exception as error:
        log_failure("Home holdings enrichment cache read", error)
        enrichments = {}
    output: dict[str, dict[str, Any]] = {}
    for holding in normalized:
        feature = _matching_feature(holding, candidates, broker)
        if feature is None:
            continue
        payload = feature.get("row_payload")
        payload = payload if isinstance(payload, dict) else {}
        record = {**feature, "row_payload": payload, "batch_id": batch_id}
        record["stage3_enrichment"] = (
            payload.get("enrichment")
            if isinstance(payload.get("enrichment"), dict)
            else enrichments.get(_normalized_key(feature.get("instrument_key")))
        )
        output[holding["identity"]] = record
    return output


def apply_live_jev_gatekeeper(feature_row: Mapping[str, Any]) -> dict[str, Any]:
    """Return the persisted Stage 2 decision for a cached scanner feature row."""
    payload = feature_row.get("row_payload")
    payload = payload if isinstance(payload, Mapping) else {}
    feature_values = payload.get("features")
    feature_values = feature_values if isinstance(feature_values, Mapping) else {}
    decision = feature_row.get("current_scanner_decision")
    if not isinstance(decision, Mapping):
        decision = payload.get("decision")
    decision = decision if isinstance(decision, Mapping) else {}
    passed = decision.get("passed")
    passed = passed if isinstance(passed, bool) else None
    reject_reasons = decision.get("reject_reasons")
    reject_reasons = (
        [str(reason) for reason in reject_reasons]
        if isinstance(reject_reasons, (list, tuple))
        else []
    )
    return {
        "passed": passed,
        "signal_tier": decision.get("signal_tier"),
        "score": decision.get("score"),
        "reject_reasons": reject_reasons,
        "investment_classification": dict(
            decision.get("investment_classification") or {}
        ),
        "horizon_tag": feature_row.get("horizon_tag") or decision.get("horizon_tag"),
        "positive_checks": feature_row.get("positive_checks"),
        "features": dict(feature_values),
    }
