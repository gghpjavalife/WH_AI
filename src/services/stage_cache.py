"""Turso-backed cache for the selected-universe pipeline stages."""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal
from uuid import uuid4

import requests

from core.logging import log_failure
from services.cloud import execute_turso_query, turso_is_configured

_LOGGER = logging.getLogger(__name__)
StageCache = Literal["universe", "stock_enrichment"]

_TABLES: dict[StageCache, str] = {
    "universe": "equity_universe",
    "stock_enrichment": "equity_stock_enrichment",
}
_STAGE_COLUMNS: dict[StageCache, tuple[str, str, str]] = {
    "universe": (
        "selection_key",
        "universe_snapshot_json",
        "updated_at",
    ),
    "stock_enrichment": (
        "enrichment_key",
        "enrichment_json",
        "fetched_at",
    ),
}
_AUXILIARY_TABLES = {
    "fundamentals": (
        "CREATE TABLE IF NOT EXISTS equity_fundamentals ("
        "symbol TEXT PRIMARY KEY, instrument_key TEXT, status TEXT NOT NULL, "
        "attempts INTEGER NOT NULL DEFAULT 0, retry_after REAL, last_updated REAL, "
        "data_json TEXT, error TEXT, lease_until REAL, lease_owner TEXT, "
        "updated_at REAL NOT NULL)"
    ),
    "history": (
        "CREATE TABLE IF NOT EXISTS daily_equity_history ("
        "instrument_key TEXT PRIMARY KEY, candles_json TEXT NOT NULL, "
        "last_synced_date TEXT, bar_count INTEGER NOT NULL, updated_at REAL NOT NULL)"
    ),
    "leases": (
        "CREATE TABLE IF NOT EXISTS equity_pipeline_leases ("
        "lease_key TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at REAL NOT NULL)"
    ),
    "theses": (
        "CREATE TABLE IF NOT EXISTS equity_ai_theses ("
        "thesis_key TEXT PRIMARY KEY, instrument_key TEXT NOT NULL, "
        "thesis_json TEXT NOT NULL, created_at REAL NOT NULL)"
    ),
    "scanner_features": (
        "CREATE TABLE IF NOT EXISTS equity_scanner_meta ("
        "universe_key TEXT PRIMARY KEY, active_batch_id TEXT NOT NULL, "
        "published_at_ist TEXT NOT NULL, total_symbols INTEGER NOT NULL, "
        "stats_json TEXT NOT NULL)"
    ),
    "pipeline_jobs": (
        "CREATE TABLE IF NOT EXISTS pipeline_jobs ("
        "job_key TEXT PRIMARY KEY, owner TEXT NOT NULL, status TEXT NOT NULL, "
        "started_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
        "finished_at TEXT, error TEXT)"
    ),
}
_AUXILIARY_COLUMNS = {
    "fundamentals": {
        "symbol": "TEXT",
        "instrument_key": "TEXT",
        "status": "TEXT NOT NULL DEFAULT 'PENDING'",
        "attempts": "INTEGER NOT NULL DEFAULT 0",
        "retry_after": "REAL",
        "last_updated": "REAL",
        "data_json": "TEXT",
        "error": "TEXT",
        "lease_until": "REAL",
        "lease_owner": "TEXT",
        "updated_at": "REAL NOT NULL DEFAULT 0",
    },
    "history": {
        "instrument_key": "TEXT",
        "candles_json": "TEXT NOT NULL DEFAULT '[]'",
        "last_synced_date": "TEXT",
        "bar_count": "INTEGER NOT NULL DEFAULT 0",
        "updated_at": "REAL NOT NULL DEFAULT 0",
    },
    "leases": {
        "lease_key": "TEXT",
        "owner": "TEXT NOT NULL DEFAULT ''",
        "expires_at": "REAL NOT NULL DEFAULT 0",
    },
    "theses": {
        "thesis_key": "TEXT",
        "instrument_key": "TEXT NOT NULL DEFAULT ''",
        "thesis_json": "TEXT NOT NULL DEFAULT '{}'",
        "created_at": "REAL NOT NULL DEFAULT 0",
    },
    "scanner_features": {
        "published_at_ist": "TEXT NOT NULL DEFAULT ''",
    },
    "pipeline_jobs": {
        "job_key": "TEXT",
        "owner": "TEXT NOT NULL DEFAULT ''",
        "status": "TEXT NOT NULL DEFAULT 'PENDING'",
        "started_at": "TEXT NOT NULL DEFAULT ''",
        "updated_at": "TEXT NOT NULL DEFAULT ''",
        "finished_at": "TEXT",
        "error": "TEXT",
    },
}
_READY_TABLES: set[str] = set()
_LEGACY_STAGE_TABLES: set[str] = set()
_TABLE_LOCK = threading.Lock()
_IST = timezone(timedelta(hours=5, minutes=30))
_MEMORY_SCANNER_FEATURES: dict[str, dict[str, dict[str, Any]]] = {}
_MEMORY_SCANNER_LOCK = threading.RLock()


def _timestamp_from_db(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError("Database timestamp is missing or invalid.")
    try:
        timestamp = float(value)
    except (TypeError, ValueError, OverflowError):
        if not isinstance(value, str):
            raise ValueError("Database timestamp is not numeric or formatted.")
        text = value.strip()
        if text.endswith(" IST"):
            text = text[:-4]
            parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
            parsed = parsed.replace(tzinfo=_IST)
        else:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=_IST)
        timestamp = parsed.timestamp()
    if not math.isfinite(timestamp):
        raise ValueError("Database timestamp must be finite.")
    return timestamp


def _timestamp_for_db(value: Any) -> str:
    timestamp = _timestamp_from_db(value)
    return datetime.fromtimestamp(timestamp, timezone.utc).astimezone(
        _IST
    ).isoformat(sep=" ", timespec="milliseconds")


def _format_existing_numeric_timestamps(
    table: str,
    columns: tuple[str, ...],
    existing: set[str] | None = None,
) -> None:
    if existing is None:
        existing = {
            str(column["name"])
            for column in execute_turso_query(f"PRAGMA table_info({table})")
        }
    for column in columns:
        if column in existing:
            execute_turso_query(
                f"UPDATE {table} SET {column} = "
                f"strftime('%Y-%m-%d %H:%M:%f', {column}, 'unixepoch', "
                "'+5 hours', '+30 minutes') || '+05:30' "
                f"WHERE typeof({column}) IN ('integer', 'real')"
            )


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if hasattr(value, "model_dump"):
        return _json_safe(value.model_dump(exclude_none=True))
    if hasattr(value, "item"):
        try:
            return _json_safe(value.item())
        except (TypeError, ValueError):
            pass
    return str(value)


def _table(stage: StageCache) -> str:
    try:
        return _TABLES[stage]
    except KeyError as error:
        raise ValueError("Unknown pipeline cache stage.") from error


def _drop_readable_timestamp_column(
    table: str, column: str, existing: set[str] | None = None
) -> None:
    if existing is None:
        existing = {
            str(item["name"])
            for item in execute_turso_query(f"PRAGMA table_info({table})")
        }
    if column in existing:
        execute_turso_query(f"ALTER TABLE {table} DROP COLUMN {column}")
        existing.remove(column)


def _ensure_table(stage: StageCache) -> None:
    table = _table(stage)
    key_column, payload_column, timestamp_column = _STAGE_COLUMNS[stage]
    if table in _READY_TABLES:
        return
    with _TABLE_LOCK:
        if table in _READY_TABLES:
            return
        execute_turso_query(
            f"CREATE TABLE IF NOT EXISTS {table} ("
            f"{key_column} TEXT PRIMARY KEY, "
            f"{payload_column} TEXT NOT NULL, "
            f"{timestamp_column} REAL NOT NULL)"
        )
        columns = execute_turso_query(f"PRAGMA table_info({table})")
        existing = {str(column["name"]) for column in columns}
        if {"cache_key", "payload_json", "fetched_at"}.issubset(existing):
            _LEGACY_STAGE_TABLES.add(table)
        else:
            _LEGACY_STAGE_TABLES.discard(table)
        _drop_readable_timestamp_column(
            table, f"{timestamp_column}_readable", existing
        )
        if table in _LEGACY_STAGE_TABLES:
            _drop_readable_timestamp_column(table, "fetched_at_readable", existing)
        definitions = {
            key_column: "TEXT",
            payload_column: "TEXT",
            timestamp_column: "REAL",
        }
        for column, definition in definitions.items():
            if column not in existing:
                execute_turso_query(
                    f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
                )
                existing.add(column)
        if table in _LEGACY_STAGE_TABLES:
            execute_turso_query(
                f"UPDATE {table} SET {key_column} = cache_key, "
                f"{payload_column} = payload_json, "
                f"{timestamp_column} = strftime('%Y-%m-%d %H:%M:%f', fetched_at, "
                "'unixepoch', '+5 hours', '+30 minutes') || '+05:30' "
                f"WHERE {key_column} IS NULL"
            )
        _format_existing_numeric_timestamps(
            table,
            (timestamp_column, "fetched_at")
            if table in _LEGACY_STAGE_TABLES
            else (timestamp_column,),
            existing,
        )
        execute_turso_query(
            f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_{key_column} "
            f"ON {table}({key_column})"
        )
        _READY_TABLES.add(table)


def _ensure_auxiliary_table(name: str) -> None:
    if name in _READY_TABLES:
        return
    with _TABLE_LOCK:
        if name in _READY_TABLES:
            return
        table = {
            "fundamentals": "equity_fundamentals",
            "history": "daily_equity_history",
            "leases": "equity_pipeline_leases",
            "theses": "equity_ai_theses",
            "scanner_features": "equity_scanner_meta",
            "pipeline_jobs": "pipeline_jobs",
        }[name]
        execute_turso_query(_AUXILIARY_TABLES[name])
        columns = execute_turso_query(f"PRAGMA table_info({table})")
        existing = {str(column["name"]) for column in columns}
        timestamp_columns = {
            "fundamentals": (
                "retry_after_readable",
                "last_updated_readable",
                "lease_until_readable",
                "updated_at_readable",
            ),
            "history": ("updated_at_readable",),
            "leases": ("expires_at_readable",),
            "theses": ("created_at_readable",),
            "scanner_features": (),
            "pipeline_jobs": (),
        }[name]
        for column in timestamp_columns:
            _drop_readable_timestamp_column(table, column, existing)
        _format_existing_numeric_timestamps(
            table,
            {
                "fundamentals": (
                    "retry_after",
                    "last_updated",
                    "lease_until",
                    "updated_at",
                ),
                "history": ("updated_at",),
                "leases": ("expires_at",),
                "theses": ("created_at",),
                "scanner_features": (),
                "pipeline_jobs": (),
            }[name],
            existing,
        )
        for column, definition in _AUXILIARY_COLUMNS[name].items():
            if column not in existing:
                execute_turso_query(
                    f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
                )
        key_column = {
            "fundamentals": "symbol",
            "history": "instrument_key",
            "leases": "lease_key",
            "theses": "thesis_key",
            "scanner_features": "universe_key",
            "pipeline_jobs": "job_key",
        }[name]
        execute_turso_query(
            f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_{key_column} "
            f"ON {table}({key_column})"
        )
        if name == "scanner_features":
            execute_turso_query(
                "CREATE TABLE IF NOT EXISTS equity_scanner_features ("
                "batch_id TEXT NOT NULL, universe_key TEXT NOT NULL, "
                "instrument_key TEXT NOT NULL, ticker TEXT NOT NULL, "
                "exchange TEXT, sector TEXT, is_fno INTEGER NOT NULL DEFAULT 0, "
                "ltp REAL, change_pct REAL, spread_pct REAL, volume REAL, "
                "turnover_20d REAL, adx_14 REAL, choppiness_14 REAL, "
                "piotroski_f REAL, altman_z REAL, promoter_pledge_pct REAL, "
                "positive_checks INTEGER, horizon_tag TEXT, return_1d_pct REAL, "
                "return_1m_pct REAL, return_3m_pct REAL, "
                "is_locked INTEGER NOT NULL DEFAULT 0, "
                "row_payload_json TEXT NOT NULL, updated_at TEXT NOT NULL, "
                "PRIMARY KEY(batch_id, instrument_key))"
            )
            feature_columns = execute_turso_query(
                "PRAGMA table_info(equity_scanner_features)"
            )
            existing_feature_columns = {
                str(column["name"]) for column in feature_columns
            }
            for return_column in (
                "return_1d_pct",
                "return_1m_pct",
                "return_3m_pct",
            ):
                if return_column not in existing_feature_columns:
                    execute_turso_query(
                        "ALTER TABLE equity_scanner_features "
                        f"ADD COLUMN {return_column} REAL"
                    )
            execute_turso_query(
                "CREATE INDEX IF NOT EXISTS idx_equity_scanner_features_batch "
                "ON equity_scanner_features(batch_id, universe_key)"
            )
            execute_turso_query(
                "CREATE INDEX IF NOT EXISTS idx_equity_scanner_features_batch_key "
                "ON equity_scanner_features(batch_id, universe_key, instrument_key)"
            )
        _READY_TABLES.add(name)


def _turso_call(operation: str, callback: Any, fallback: Any) -> Any:
    if not turso_is_configured():
        return fallback
    try:
        return callback()
    except Exception as error:
        log_failure(operation, error)
        return fallback


def read_fundamental_record(symbol: str) -> dict[str, Any] | None:
    def read() -> dict[str, Any] | None:
        _ensure_auxiliary_table("fundamentals")
        rows = execute_turso_query(
            "SELECT instrument_key, status, attempts, retry_after, last_updated, "
            "data_json, error, lease_until, lease_owner, updated_at "
            "FROM equity_fundamentals WHERE symbol = ?",
            (symbol,),
        )
        if not rows:
            return None
        row = rows[0]
        data = json.loads(row["data_json"]) if row.get("data_json") else None
        return {
            "symbol": symbol,
            "instrument_key": row.get("instrument_key"),
            "status": row["status"],
            "attempts": int(row.get("attempts") or 0),
            "retry_after": (
                _timestamp_from_db(row["retry_after"])
                if row.get("retry_after") is not None
                else None
            ),
            "last_updated": (
                _timestamp_from_db(row["last_updated"])
                if row.get("last_updated") is not None
                else None
            ),
            "data": data,
            "error": row.get("error"),
            "lease_until": (
                _timestamp_from_db(row["lease_until"])
                if row.get("lease_until") is not None
                else None
            ),
            "lease_owner": row.get("lease_owner"),
        }

    return _turso_call("Turso fundamentals read", read, None)


def read_fundamental_records() -> list[dict[str, Any]]:
    def read() -> list[dict[str, Any]]:
        _ensure_auxiliary_table("fundamentals")
        rows = execute_turso_query(
            "SELECT symbol, instrument_key, status, attempts, retry_after, "
            "last_updated, data_json, error, lease_until, lease_owner, updated_at "
            "FROM equity_fundamentals"
        )
        output = []
        for row in rows:
            output.append(
                {
                    "symbol": str(row["symbol"]),
                    "instrument_key": row.get("instrument_key"),
                    "status": row["status"],
                    "attempts": int(row.get("attempts") or 0),
                    "retry_after": (
                        _timestamp_from_db(row["retry_after"])
                        if row.get("retry_after") is not None
                        else None
                    ),
                    "last_updated": (
                        _timestamp_from_db(row["last_updated"])
                        if row.get("last_updated") is not None
                        else None
                    ),
                    "data": json.loads(row["data_json"]) if row.get("data_json") else None,
                    "error": row.get("error"),
                    "lease_until": (
                        _timestamp_from_db(row["lease_until"])
                        if row.get("lease_until") is not None
                        else None
                    ),
                    "lease_owner": row.get("lease_owner"),
                }
            )
        return output

    return _turso_call("Turso fundamentals scan", read, [])


def upsert_fundamental_record(record: Mapping[str, Any]) -> None:
    symbol = str(record["symbol"])

    def write() -> None:
        _ensure_auxiliary_table("fundamentals")
        data = record.get("data")
        execute_turso_query(
            "INSERT INTO equity_fundamentals("
            "symbol, instrument_key, status, attempts, retry_after, last_updated, "
            "data_json, error, lease_until, lease_owner, updated_at"
            ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(symbol) DO UPDATE SET "
            "instrument_key = excluded.instrument_key, status = excluded.status, "
            "attempts = excluded.attempts, retry_after = excluded.retry_after, "
            "last_updated = excluded.last_updated, data_json = excluded.data_json, "
            "error = excluded.error, lease_until = excluded.lease_until, "
            "lease_owner = excluded.lease_owner, updated_at = excluded.updated_at",
            (
                symbol,
                record.get("instrument_key"),
                record.get("status", "PENDING"),
                int(record.get("attempts") or 0),
                _timestamp_for_db(record["retry_after"])
                if record.get("retry_after") is not None
                else None,
                _timestamp_for_db(record["last_updated"])
                if record.get("last_updated") is not None
                else None,
                json.dumps(_json_safe(data), separators=(",", ":"), allow_nan=False)
                if data is not None
                else None,
                record.get("error"),
                _timestamp_for_db(record["lease_until"])
                if record.get("lease_until") is not None
                else None,
                record.get("lease_owner"),
                _timestamp_for_db(
                    record.get("updated_at") or datetime.now().timestamp()
                ),
            ),
        )

    _turso_call("Turso fundamentals upsert", write, None)


def read_daily_equity_history(instrument_key: str) -> dict[str, Any] | None:
    def read() -> dict[str, Any] | None:
        _ensure_auxiliary_table("history")
        rows = execute_turso_query(
            "SELECT candles_json, last_synced_date, bar_count, updated_at "
            "FROM daily_equity_history WHERE instrument_key = ?",
            (instrument_key,),
        )
        if not rows:
            return None
        row = rows[0]
        return {
            "candles": json.loads(row["candles_json"]),
            "last_synced_date": row.get("last_synced_date"),
            "bar_count": int(row.get("bar_count") or 0),
            "updated_at": _timestamp_from_db(row["updated_at"]),
        }

    return _turso_call("Turso daily history read", read, None)


def upsert_daily_equity_history(
    instrument_key: str, record: Mapping[str, Any]
) -> None:
    def write() -> None:
        _ensure_auxiliary_table("history")
        candles = record.get("candles", [])
        execute_turso_query(
            "INSERT INTO daily_equity_history("
            "instrument_key, candles_json, last_synced_date, bar_count, updated_at"
            ") VALUES(?, ?, ?, ?, ?) "
            "ON CONFLICT(instrument_key) DO UPDATE SET "
            "candles_json = excluded.candles_json, "
            "last_synced_date = excluded.last_synced_date, "
            "bar_count = excluded.bar_count, updated_at = excluded.updated_at",
            (
                instrument_key,
                json.dumps(_json_safe(candles), separators=(",", ":"), allow_nan=False),
                record.get("last_synced_date"),
                int(record.get("bar_count") or len(candles)),
                _timestamp_for_db(
                    record.get("updated_at") or datetime.now().timestamp()
                ),
            ),
        )

    _turso_call("Turso daily history upsert", write, None)


def read_daily_equity_histories(instrument_keys: list[str]) -> dict[str, dict[str, Any]]:
    if not instrument_keys:
        return {}

    def read() -> dict[str, dict[str, Any]]:
        _ensure_auxiliary_table("history")
        rows = execute_turso_query(
            "SELECT instrument_key, candles_json, last_synced_date, bar_count, updated_at "
            "FROM daily_equity_history WHERE instrument_key IN "
            f"({','.join('?' for _ in instrument_keys)})",
            tuple(instrument_keys),
        )
        return {
            str(row["instrument_key"]): {
                "candles": json.loads(row["candles_json"]),
                "last_synced_date": row.get("last_synced_date"),
                "bar_count": int(row.get("bar_count") or 0),
                "updated_at": _timestamp_from_db(row["updated_at"]),
            }
            for row in rows
        }

    return _turso_call("Turso daily history batch read", read, {})


def read_equity_stock_enrichment_records() -> list[dict[str, Any]]:
    """Read the enrichment cache in bounded chunks for scanner snapshot matching."""
    if not turso_is_configured():
        return []
    try:
        _ensure_table("stock_enrichment")
        records: list[dict[str, Any]] = []
        offset = 0
        while True:
            rows = execute_turso_query(
                "SELECT enrichment_key, enrichment_json, fetched_at "
                "FROM equity_stock_enrichment ORDER BY enrichment_key "
                "LIMIT 1000 OFFSET ?",
                (offset,),
            )
            for row in rows:
                try:
                    enrichment = json.loads(row.get("enrichment_json") or "{}")
                    fetched_at = _timestamp_from_db(row.get("fetched_at"))
                except (TypeError, ValueError, json.JSONDecodeError):
                    continue
                if isinstance(enrichment, dict) and math.isfinite(fetched_at):
                    records.append(
                        {
                            "enrichment_key": str(row.get("enrichment_key") or ""),
                            "enrichment": enrichment,
                            "fetched_at": fetched_at,
                        }
                    )
            if len(rows) < 1000:
                break
            offset += 1000
        return records
    except requests.exceptions.ReadTimeout:
        _LOGGER.warning(
            "Turso equity stock enrichment scan timed out; using embedded scanner data."
        )
        return []
    except Exception as error:
        log_failure("Turso equity stock enrichment scan", error)
        return []


def merge_equity_stock_enrichment(
    feature_rows: Sequence[Mapping[str, Any]],
    enrichment_records: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Attach the newest enrichment by instrument key, ISIN, then exchange/ticker."""
    rows = [dict(row) for row in feature_rows]

    def normalized(value: Any) -> str:
        return str(value or "").strip().upper().replace(":", "|")

    def ticker(value: Any) -> str:
        return (
            normalized(value)
            .removesuffix(".NS")
            .removesuffix(".BO")
            .removesuffix("-EQ")
        )

    sources: dict[str, dict[str, Any]] = {}
    by_isin: dict[str, list[str]] = {}
    by_listing: dict[tuple[str, str], list[str]] = {}
    hashed_keys: dict[str, str] = {}
    try:
        from core.config import configured_value
        from services.stage3_lazy_enrichment import _cache_key

        analytics_token = str(
            configured_value("UPSTOX_ANALYTICS_TOKEN", "") or ""
        ).strip()
    except ImportError:
        analytics_token = ""
        _cache_key = None

    for row in rows:
        key = normalized(row.get("instrument_key"))
        if not key:
            continue
        payload = row.get("row_payload")
        payload = payload if isinstance(payload, Mapping) else {}
        instrument = payload.get("instrument")
        instrument = instrument if isinstance(instrument, Mapping) else {}
        isin = normalized(instrument.get("isin") or instrument.get("ISIN"))
        symbol = ticker(
            instrument.get("symbol")
            or instrument.get("trading_symbol")
            or row.get("ticker")
        )
        exchange = normalized(row.get("exchange"))
        if not exchange:
            segment = normalized(instrument.get("segment"))
            exchange = (
                "BSE"
                if segment == "BSE_EQ" or key.startswith("BSE_EQ|")
                else "NSE"
                if segment == "NSE_EQ" or key.startswith("NSE_EQ|")
                else ""
            )
        source = {
            "row": row,
            "key": key,
            "isin": isin,
            "ticker": symbol,
            "exchange": exchange,
        }
        sources[key] = source
        if isin:
            by_isin.setdefault(isin, []).append(key)
        if exchange and symbol:
            by_listing.setdefault((exchange, symbol), []).append(key)
        if callable(_cache_key):
            cache_key = _cache_key(
                key,
                str(row.get("ticker") or symbol),
                exchange or "NSE",
                analytics_token,
            )
            hashed_keys[str(cache_key)] = key

    latest: dict[str, tuple[float, Mapping[str, Any]]] = {}
    for record in enrichment_records:
        enrichment = record.get("enrichment")
        if not isinstance(enrichment, Mapping):
            continue
        payload = enrichment
        instrument = payload.get("instrument")
        instrument = instrument if isinstance(instrument, Mapping) else {}
        key = normalized(
            payload.get("instrument_key")
            or payload.get("key")
            or instrument.get("instrument_key")
        )
        if key not in sources:
            key = hashed_keys.get(str(record.get("enrichment_key") or ""), "")
        if key not in sources:
            isin = normalized(
                payload.get("isin")
                or payload.get("ISIN")
                or instrument.get("isin")
                or instrument.get("ISIN")
            )
            candidates = by_isin.get(isin, []) if isin else []
            exchange = normalized(payload.get("exchange") or instrument.get("exchange"))
            if not exchange:
                segment = normalized(instrument.get("segment"))
                exchange = (
                    "BSE"
                    if segment == "BSE_EQ"
                    else "NSE"
                    if segment == "NSE_EQ"
                    else ""
                )
            key = next(
                (
                    candidate
                    for candidate in candidates
                    if not exchange or sources[candidate]["exchange"] == exchange
                ),
                "",
            )
        if key not in sources:
            symbol = ticker(
                payload.get("symbol")
                or payload.get("ticker")
                or instrument.get("symbol")
                or instrument.get("trading_symbol")
            )
            exchange = normalized(payload.get("exchange") or instrument.get("exchange"))
            if not exchange and symbol.endswith(".BO"):
                exchange = "BSE"
            candidates = by_listing.get((exchange, symbol), []) if exchange else []
            key = candidates[0] if candidates else ""
        try:
            fetched_at = float(record.get("fetched_at") or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if key in sources and fetched_at > latest.get(key, (0.0, {}))[0]:
            latest[key] = (fetched_at, payload)

    for key, (fetched_at, enrichment) in latest.items():
        row = sources[key]["row"]
        payload = row.get("row_payload")
        payload = dict(payload) if isinstance(payload, Mapping) else {}
        embedded = payload.get("enrichment")
        embedded_time = (
            embedded.get("fetched_at")
            if isinstance(embedded, Mapping)
            else None
        )
        try:
            if embedded_time is not None and float(embedded_time) > fetched_at:
                continue
        except (TypeError, ValueError, OverflowError):
            pass
        payload["enrichment"] = {**dict(enrichment), "fetched_at": fetched_at}
        row["row_payload"] = payload
        row["stage3_enrichment"] = payload["enrichment"]
        row["enrichment_updated_at"] = fetched_at
    return rows


def backfill_equity_scanner_feature_data(
    feature_rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Backfill historical returns and missing F-score/Z-score values from Turso."""
    from services.stage2_feature_gatekeeper import fundamental_grade_label

    rows = [dict(row) for row in feature_rows]
    if not rows or not turso_is_configured():
        return rows
    keys = list(
        dict.fromkeys(
            str(row.get("instrument_key") or "").strip().upper()
            for row in rows
            if str(row.get("instrument_key") or "").strip()
        )
    )
    symbols = set()
    for row in rows:
        symbol = str(row.get("ticker") or "").strip().upper()
        if symbol:
            symbols.add(symbol)
            symbols.add(symbol.removesuffix(".BO").removesuffix(".NS"))

    histories: dict[str, list[Any]] = {}
    fundamentals: dict[str, dict[str, Any]] = {}
    try:
        if keys:
            _ensure_auxiliary_table("history")
            for start in range(0, len(keys), 400):
                batch = keys[start : start + 400]
                found = execute_turso_query(
                    "SELECT instrument_key, candles_json FROM daily_equity_history "
                    "WHERE instrument_key IN ("
                    + ",".join("?" for _ in batch)
                    + ")",
                    tuple(batch),
                )
                for record in found:
                    try:
                        candles = json.loads(record.get("candles_json") or "[]")
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if isinstance(candles, list):
                        histories[normalized_key(record.get("instrument_key"))] = candles
    except requests.exceptions.ReadTimeout:
        _LOGGER.warning("Turso daily-equity history backfill timed out.")
    except Exception as error:
        log_failure("Turso daily-equity history backfill", error)

    try:
        if symbols:
            _ensure_auxiliary_table("fundamentals")
            ordered_symbols = sorted(symbols)
            for start in range(0, len(ordered_symbols), 400):
                batch = ordered_symbols[start : start + 400]
                found = execute_turso_query(
                    "SELECT symbol, data_json FROM equity_fundamentals WHERE "
                    "upper(symbol) IN ("
                    + ",".join("?" for _ in batch)
                    + ")",
                    tuple(batch),
                )
                for record in found:
                    try:
                        data = json.loads(record.get("data_json") or "{}")
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if isinstance(data, dict):
                        fundamentals[str(record.get("symbol") or "").upper()] = data
    except requests.exceptions.ReadTimeout:
        _LOGGER.warning("Turso equity-fundamentals backfill timed out.")
    except Exception as error:
        log_failure("Turso equity-fundamentals backfill", error)

    for row in rows:
        key = normalized_key(row.get("instrument_key"))
        payload = row.get("row_payload")
        payload = dict(payload) if isinstance(payload, Mapping) else {}
        quote = payload.get("quote")
        quote = quote if isinstance(quote, Mapping) else {}
        features = payload.get("features")
        features = dict(features) if isinstance(features, Mapping) else {}

        def existing_return(field: str) -> float | None:
            numbers = []
            for value in (
                row.get(field),
                payload.get(field),
                features.get(field),
            ):
                try:
                    number = float(value)
                except (TypeError, ValueError, OverflowError):
                    continue
                if math.isfinite(number):
                    numbers.append(number)
            return next(
                (number for number in numbers if number != 0),
                numbers[0] if numbers else None,
            )

        candles = histories.get(key, [])
        closes = []
        for candle in candles:
            value = (
                candle.get("close")
                if isinstance(candle, Mapping)
                else candle[4]
                if isinstance(candle, (list, tuple)) and len(candle) > 4
                else None
            )
            try:
                close = float(value)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(close) and close > 0:
                closes.append(close)
        last_price = quote.get("last_price")
        try:
            current_close = float(last_price)
            if not math.isfinite(current_close) or current_close <= 0:
                current_close = closes[-1] if closes else None
        except (TypeError, ValueError, OverflowError):
            current_close = closes[-1] if closes else None

        daily = row.get("change_pct")
        if daily is None:
            daily = quote.get("change_pct")
        try:
            daily = float(daily) if daily is not None else None
        except (TypeError, ValueError, OverflowError):
            daily = None
        if daily is None or not math.isfinite(daily) or daily == 0:
            calculated_daily = (
                (closes[-1] - closes[-2]) / closes[-2] * 100
                if len(closes) >= 2
                else None
            )
            cached_daily = existing_return("return_1d_pct")
            daily = (
                calculated_daily
                if calculated_daily is not None
                else cached_daily
                if cached_daily is not None
                else daily
            )
        monthly = (
            (current_close - closes[-22]) / closes[-22] * 100
            if current_close is not None and len(closes) >= 22
            else existing_return("return_1m_pct")
        )
        quarterly = (
            (current_close - closes[-64]) / closes[-64] * 100
            if current_close is not None and len(closes) >= 64
            else existing_return("return_3m_pct")
        )
        features.update(
            return_1d_pct=daily,
            return_1m_pct=monthly,
            return_3m_pct=quarterly,
        )
        row["return_1d_pct"] = daily
        row["return_1m_pct"] = monthly
        row["return_3m_pct"] = quarterly

        ticker = str(row.get("ticker") or "").strip().upper()
        base_symbol = ticker.removesuffix(".BO").removesuffix(".NS")
        fundamentals_data = fundamentals.get(ticker) or fundamentals.get(base_symbol) or {}
        fundamental_values = payload.get("fundamentals")
        fundamental_values = (
            dict(fundamental_values)
            if isinstance(fundamental_values, Mapping)
            else {}
        )
        for target, aliases in (
            ("piotroski_f", ("piotroski_f", "piotroski_f_score")),
            ("altman_z", ("altman_z", "altman_z_score")),
        ):
            value = row.get(target)
            if value is None:
                value = next(
                    (
                        fundamentals_data.get(alias)
                        for alias in aliases
                        if fundamentals_data.get(alias) is not None
                    ),
                    None,
                )
            if value is not None:
                try:
                    value = float(value)
                    if not math.isfinite(value):
                        value = None
                except (TypeError, ValueError, OverflowError):
                    value = None
            row[target] = value
            if value is not None:
                fundamental_key = (
                    "piotroski_f_score"
                    if target == "piotroski_f"
                    else "altman_z_score"
                )
                if fundamental_values.get(fundamental_key) is None:
                    fundamental_values[fundamental_key] = value
        payload["features"] = features
        payload["fundamentals"] = fundamental_values
        payload["return_1d_pct"] = daily
        payload["return_1m_pct"] = monthly
        payload["return_3m_pct"] = quarterly
        payload["fund_grade_label"] = fundamental_grade_label(
            row.get("piotroski_f"), row.get("altman_z")
        )
        row["row_payload"] = payload
    return rows


def normalized_key(value: Any) -> str:
    return str(value or "").strip().upper().replace(":", "|")


def read_daily_equity_history_states(
    instrument_keys: list[str],
) -> dict[str, dict[str, Any]]:
    """Read history checkpoints in bounded batches without transferring candles."""
    if not turso_is_configured():
        return {}
    keys = list(dict.fromkeys(str(key).strip().upper() for key in instrument_keys))
    if not keys:
        return {}

    def read() -> dict[str, dict[str, Any]]:
        _ensure_auxiliary_table("history")
        records: dict[str, dict[str, Any]] = {}
        for start in range(0, len(keys), 500):
            batch = keys[start : start + 500]
            rows = execute_turso_query(
                "SELECT instrument_key, last_synced_date, bar_count "
                "FROM daily_equity_history WHERE instrument_key IN "
                f"({','.join('?' for _ in batch)})",
                tuple(batch),
            )
            for row in rows:
                records[str(row["instrument_key"]).strip().upper()] = {
                    "last_synced_date": row.get("last_synced_date"),
                    "bar_count": int(row.get("bar_count") or 0),
                }

        return records

    records = _turso_call("Turso daily history checkpoint read", read, None)
    if not isinstance(records, dict):
        raise RuntimeError("Could not read daily-history checkpoints from Turso.")
    return records


def acquire_pipeline_lease(
    lease_key: str, owner: str, now: float, expires_at: float
) -> bool | None:
    def acquire() -> bool:
        _ensure_auxiliary_table("leases")
        rows = execute_turso_query(
            "INSERT INTO equity_pipeline_leases(lease_key, owner, expires_at) "
            "VALUES(?, ?, ?) ON CONFLICT(lease_key) DO UPDATE SET "
            "owner = excluded.owner, expires_at = excluded.expires_at "
            "WHERE julianday(equity_pipeline_leases.expires_at) "
            "<= julianday(?, 'unixepoch') RETURNING lease_key",
            (lease_key, owner, _timestamp_for_db(expires_at), now),
        )
        return bool(rows)

    return _turso_call("Turso pipeline lease acquisition", acquire, None)


def release_pipeline_lease(lease_key: str, owner: str) -> None:
    def release() -> None:
        _ensure_auxiliary_table("leases")
        execute_turso_query(
            "DELETE FROM equity_pipeline_leases WHERE lease_key = ? AND owner = ?",
            (lease_key, owner),
        )

    _turso_call("Turso pipeline lease release", release, None)


def renew_pipeline_lease(
    lease_key: str, owner: str, expires_at: float
) -> bool | None:
    def renew() -> bool:
        _ensure_auxiliary_table("leases")
        rows = execute_turso_query(
            "UPDATE equity_pipeline_leases SET expires_at = ? "
            "WHERE lease_key = ? AND owner = ? RETURNING lease_key",
            (_timestamp_for_db(expires_at), lease_key, owner),
        )
        return bool(rows)

    return _turso_call("Turso pipeline lease renewal", renew, None)


def acquire_upstox_options_slot(
    *, interval_seconds: float = 0.5, timeout_seconds: float = 30.0
) -> None:
    """Reserve one cross-worker Upstox options request slot using the shared lease."""
    if interval_seconds <= 0 or timeout_seconds <= 0:
        raise ValueError("Rate-limit interval and timeout must be positive.")
    if not turso_is_configured():
        return
    deadline = time.monotonic() + timeout_seconds
    owner = uuid4().hex
    while True:
        now = time.time()
        acquired = acquire_pipeline_lease(
            "rate_limit:upstox_options",
            owner,
            now,
            now + interval_seconds,
        )
        if acquired is True:
            return
        if acquired is None:
            raise RuntimeError("Could not reserve the shared Upstox options rate slot.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Timed out waiting for the shared Upstox options rate slot.")
        time.sleep(min(0.05, remaining))


def read_ai_thesis(cache_key: str) -> dict[str, Any] | None:
    def read() -> dict[str, Any] | None:
        _ensure_auxiliary_table("theses")
        rows = execute_turso_query(
            "SELECT thesis_json, created_at FROM equity_ai_theses "
            "WHERE thesis_key = ?",
            (cache_key,),
        )
        if not rows:
            return None
        return {
            "payload": json.loads(rows[0]["thesis_json"]),
            "created_at": _timestamp_from_db(rows[0]["created_at"]),
        }

    return _turso_call("Turso AI thesis read", read, None)


def upsert_ai_thesis(
    cache_key: str,
    instrument_key: str,
    thesis: Mapping[str, Any],
    created_at: float,
) -> None:
    def write() -> None:
        _ensure_auxiliary_table("theses")
        execute_turso_query(
            "INSERT INTO equity_ai_theses("
            "thesis_key, instrument_key, thesis_json, created_at"
            ") VALUES(?, ?, ?, ?) ON CONFLICT(thesis_key) DO UPDATE SET "
            "instrument_key = excluded.instrument_key, "
            "thesis_json = excluded.thesis_json, created_at = excluded.created_at",
            (
                cache_key,
                instrument_key,
                json.dumps(_json_safe(thesis), separators=(",", ":"), allow_nan=False),
                _timestamp_for_db(created_at),
            ),
        )

    _turso_call("Turso AI thesis upsert", write, None)


def read_stage_cache(stage: StageCache, cache_key: str) -> dict[str, Any] | None:
    """Read one cached stage payload; return None when Turso is not configured."""
    if not turso_is_configured():
        return None
    try:
        table = _table(stage)
        key_column, payload_column, timestamp_column = _STAGE_COLUMNS[stage]
        _ensure_table(stage)
        rows = execute_turso_query(
            f"SELECT {payload_column} AS payload_json, "
            f"{timestamp_column} AS fetched_at FROM {table} "
            f"WHERE {key_column} = ?",
            (cache_key,),
        )
    except Exception as error:
        log_failure("Turso stage cache read", error)
        return None
    if not rows:
        return None
    row = rows[0]
    try:
        payload = json.loads(row["payload_json"])
        fetched_at = _timestamp_from_db(row["fetched_at"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return {"payload": payload, "fetched_at": fetched_at}


def read_stage_cache_many(
    stage: StageCache, cache_keys: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """Read a set of cached stage payloads with one Turso query."""
    if not turso_is_configured() or not cache_keys:
        return {}
    keys = list(dict.fromkeys(key for key in cache_keys if key))
    if not keys:
        return {}
    try:
        table = _table(stage)
        key_column, payload_column, timestamp_column = _STAGE_COLUMNS[stage]
        _ensure_table(stage)
        rows = execute_turso_query(
            f"SELECT {key_column} AS cache_key, "
            f"{payload_column} AS payload_json, "
            f"{timestamp_column} AS fetched_at FROM {table} "
            f"WHERE {key_column} IN ({','.join('?' for _ in keys)})",
            tuple(keys),
        )
    except requests.exceptions.ReadTimeout:
        _LOGGER.warning(
            "Turso secondary %s enrichment lookup timed out; using embedded scanner data.",
            stage,
        )
        return {}
    except Exception as error:
        log_failure("Turso stage cache batch read", error)
        return {}
    output: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            cache_key = str(row["cache_key"])
            payload = json.loads(row["payload_json"])
            fetched_at = _timestamp_from_db(row["fetched_at"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            output[cache_key] = {"payload": payload, "fetched_at": fetched_at}
    return output


def scan_stage_cache(
    stage: StageCache, key_prefix: str
) -> list[dict[str, Any]]:
    """Read records in a stage table matching an exact key prefix."""
    if not turso_is_configured():
        return []
    try:
        table = _table(stage)
        key_column, payload_column, timestamp_column = _STAGE_COLUMNS[stage]
        _ensure_table(stage)
        rows = execute_turso_query(
            f"SELECT {key_column} AS cache_key, "
            f"{payload_column} AS payload_json, "
            f"{timestamp_column} AS fetched_at FROM {table} "
            f"WHERE {key_column} LIKE ?",
            (key_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",),
        )
    except Exception as error:
        log_failure("Turso stage cache scan", error)
        return []
    output = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"])
            fetched_at = _timestamp_from_db(row["fetched_at"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            output.append(
                {
                    "cache_key": str(row["cache_key"]),
                    "payload": payload,
                    "fetched_at": fetched_at,
                }
            )
    return output


def write_stage_cache(
    stage: StageCache,
    cache_key: str,
    payload: Mapping[str, Any],
    fetched_at: float,
) -> None:
    """Create the stage table if needed and upsert a JSON-safe cache payload."""
    if not turso_is_configured():
        return
    try:
        table = _table(stage)
        key_column, payload_column, timestamp_column = _STAGE_COLUMNS[stage]
        _ensure_table(stage)
        payload_json = json.dumps(
            _json_safe(payload),
            separators=(",", ":"),
            sort_keys=True,
            allow_nan=False,
        )
        columns = [key_column, payload_column, timestamp_column]
        formatted_timestamp = _timestamp_for_db(fetched_at)
        values: list[Any] = [cache_key, payload_json, formatted_timestamp]
        updates = [
            f"{payload_column} = excluded.{payload_column}",
            f"{timestamp_column} = excluded.{timestamp_column}",
        ]
        if table in _LEGACY_STAGE_TABLES:
            columns.extend(["cache_key", "payload_json", "fetched_at"])
            values.extend([cache_key, payload_json, formatted_timestamp])
            updates.extend(
                [
                    "cache_key = excluded.cache_key",
                    "payload_json = excluded.payload_json",
                    "fetched_at = excluded.fetched_at",
                ]
            )
        execute_turso_query(
            f"INSERT INTO {table}({', '.join(columns)}) "
            f"VALUES({', '.join('?' for _ in values)}) "
            f"ON CONFLICT({key_column}) DO UPDATE SET "
            f"{', '.join(updates)}",
            values,
        )
    except Exception as error:
        log_failure("Turso stage cache upsert", error)


def publish_equity_scanner_snapshot(
    batch_id: str,
    rows: list[Mapping[str, Any]],
    published_at: float,
) -> bool:
    """Adapt producer snapshots to the active scanner feature tables."""
    if not turso_is_configured():
        return False
    feature_rows: list[dict[str, Any]] = []
    for row in rows:
        instrument_key = str(row.get("instrument_key") or "").strip().upper()
        symbol = str(row.get("symbol") or "").strip().upper()
        exchange = str(row.get("exchange") or "").strip().upper()
        if not instrument_key or not symbol or exchange not in {"NSE", "BSE"}:
            raise ValueError("Scanner snapshot rows require a key, symbol, and exchange.")
        payload = _json_safe(row.get("payload") or {})
        if not isinstance(payload, dict):
            raise ValueError("Scanner snapshot payloads must be JSON objects.")
        scan = payload.get("scan")
        scan = scan if isinstance(scan, Mapping) else {}
        instrument = payload.get("instrument")
        instrument = instrument if isinstance(instrument, Mapping) else {}
        quote = payload.get("quote")
        quote = quote if isinstance(quote, Mapping) else {}
        technical = payload.get("features")
        technical = technical if isinstance(technical, Mapping) else {}
        decision = payload.get("decision")
        decision = decision if isinstance(decision, Mapping) else {}
        fundamentals = payload.get("fundamentals")
        fundamentals = fundamentals if isinstance(fundamentals, Mapping) else {}
        feature_rows.append(
            {
                "instrument_key": instrument_key,
                "ticker": symbol,
                "exchange": exchange,
                "sector": instrument.get("sector") or fundamentals.get("sector"),
                "is_fno": payload.get("is_fno", instrument.get("is_fno")),
                "ltp": quote.get("last_price", scan.get("LTP")),
                "change_pct": quote.get("change_pct", scan.get("Change_pct")),
                "spread_pct": quote.get(
                    "bid_ask_spread_pct", scan.get("Spread_pct")
                ),
                "volume": quote.get("volume", scan.get("Volume")),
                "adx_14": technical.get("adx_14"),
                "choppiness_14": technical.get("choppiness_14"),
                "piotroski_f": fundamentals.get("piotroski_f_score"),
                "altman_z": fundamentals.get("altman_z_score"),
                "promoter_pledge_pct": fundamentals.get("promoter_pledge_pct"),
                "positive_checks": scan.get("Positive_signals"),
                "horizon_tag": decision.get("horizon_tag")
                or scan.get("Investment_tag"),
                "return_1m_pct": technical.get("return_1m_pct"),
                "return_1d_pct": technical.get("return_1d_pct"),
                "return_3m_pct": technical.get("return_3m_pct"),
                "is_locked": quote.get("is_circuit_locked"),
                "row_payload": payload,
            }
        )
    return publish_equity_scanner_features(
        batch_id, "ALL_NSE_BSE", feature_rows, published_at
    )


def read_equity_scanner_snapshot() -> dict[str, Any] | None:
    """Adapt the active feature batch to the scanner's snapshot interface."""
    meta = read_equity_scanner_meta("ALL_NSE_BSE")
    if not isinstance(meta, dict):
        return None
    batch_id = str(meta.get("active_batch_id") or "")
    if not batch_id:
        return None
    feature_rows = read_equity_scanner_features(batch_id, "ALL_NSE_BSE")
    expected_count = int(meta.get("total_symbols") or 0)
    if len(feature_rows) != expected_count:
        return None
    rows = []
    for record in feature_rows:
        payload = record.get("row_payload")
        if not isinstance(payload, dict):
            continue
        payload = dict(payload)
        payload.setdefault(
            "scanner_fields",
            {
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
                    "return_1d_pct",
                    "return_1m_pct",
                    "return_3m_pct",
                    "is_fno",
                    "is_locked",
                    "stage2_passed",
                )
            },
        )
        rows.append(
            {
                "instrument_key": str(record["instrument_key"]),
                "symbol": str(record["ticker"]),
                "exchange": str(record.get("exchange") or ""),
                "payload": payload,
            }
        )
    if len(rows) != expected_count:
        return None
    return {
        "batch_id": batch_id,
        "published_at": meta.get("published_at"),
        "row_count": expected_count,
        "rows": rows,
    }


_SCANNER_FEATURE_COLUMNS = (
    "batch_id",
    "universe_key",
    "instrument_key",
    "ticker",
    "exchange",
    "sector",
    "is_fno",
    "ltp",
    "change_pct",
    "spread_pct",
    "volume",
    "turnover_20d",
    "adx_14",
    "choppiness_14",
    "piotroski_f",
    "altman_z",
    "promoter_pledge_pct",
    "positive_checks",
    "horizon_tag",
    "return_1d_pct",
    "return_1m_pct",
    "return_3m_pct",
    "is_locked",
    "row_payload_json",
    "updated_at",
)


def publish_equity_scanner_features(
    batch_id: str,
    universe_key: str,
    rows: list[Mapping[str, Any]],
    published_at: float,
    stats: Mapping[str, Any] | None = None,
) -> bool:
    """Write a complete feature batch before atomically advancing its pointer."""
    batch_id = str(batch_id).strip()
    universe_key = str(universe_key).strip()
    if not batch_id or not universe_key:
        raise ValueError("Scanner feature batches require batch and universe keys.")

    updated_at = _timestamp_for_db(published_at)
    encoded_rows: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for row in rows:
        key = str(row.get("instrument_key") or "").strip().upper()
        ticker = str(row.get("ticker") or row.get("symbol") or "").strip().upper()
        if not key or not ticker:
            raise ValueError("Scanner features require an instrument key and ticker.")
        if key in seen_keys:
            raise ValueError(f"Duplicate scanner feature key: {key}.")
        seen_keys.add(key)
        exchange = str(row.get("exchange") or "").strip().upper() or None
        if exchange not in {None, "NSE", "BSE"}:
            raise ValueError(f"Unsupported scanner exchange: {exchange}.")
        values = {
            column: _json_safe(row.get(column))
            for column in _SCANNER_FEATURE_COLUMNS
        }
        raw_payload = row.get("row_payload")
        if raw_payload is None and isinstance(row.get("row_payload_json"), str):
            try:
                raw_payload = json.loads(row["row_payload_json"])
            except json.JSONDecodeError as error:
                raise ValueError("Scanner feature payload JSON is invalid.") from error
        if not isinstance(raw_payload, Mapping):
            raise ValueError("Scanner feature row_payload must be a JSON object.")
        values.update(
            batch_id=batch_id,
            universe_key=universe_key,
            instrument_key=key,
            ticker=ticker,
            exchange=exchange,
            is_fno=int(row.get("is_fno") is True or row.get("is_fno") == 1),
            is_locked=int(
                row.get("is_locked") is True or row.get("is_locked") == 1
            ),
            row_payload_json=json.dumps(
                _json_safe(raw_payload),
                separators=(",", ":"),
                allow_nan=False,
            ),
            updated_at=updated_at,
        )
        encoded_rows.append(values)

    stats_json = json.dumps(
        _json_safe(dict(stats or {})), separators=(",", ":"), allow_nan=False
    )
    if not turso_is_configured():
        with _MEMORY_SCANNER_LOCK:
            batches = _MEMORY_SCANNER_FEATURES.setdefault(universe_key, {})
            batches[batch_id] = {
                "meta": {
                    "universe_key": universe_key,
                    "active_batch_id": batch_id,
                    "published_at_ist": updated_at,
                    "published_at": _timestamp_from_db(updated_at),
                    "total_symbols": len(encoded_rows),
                    "stats_json": stats_json,
                    "stats": json.loads(stats_json),
                },
                "rows": [
                    {
                        **row,
                        "row_payload": json.loads(row["row_payload_json"]),
                        "updated_at_epoch": _timestamp_from_db(row["updated_at"]),
                    }
                    for row in encoded_rows
                ],
            }
            for old_batch in sorted(batches, reverse=True)[2:]:
                del batches[old_batch]
        return True

    def write() -> bool:
        _ensure_auxiliary_table("scanner_features")
        execute_turso_query(
            "DELETE FROM equity_scanner_features WHERE batch_id = ? "
            "AND universe_key = ?",
            (batch_id, universe_key),
        )
        for start in range(0, len(encoded_rows), 250):
            batch = encoded_rows[start : start + 250]
            execute_turso_query(
                "INSERT INTO equity_scanner_features("
                + ", ".join(_SCANNER_FEATURE_COLUMNS)
                + ") SELECT "
                + ", ".join(
                    "json_extract(value, '$."
                    + column
                    + "')"
                    for column in _SCANNER_FEATURE_COLUMNS
                )
                + " FROM json_each(?)",
                (json.dumps(batch, separators=(",", ":"), allow_nan=False),),
            )
        count_rows = execute_turso_query(
            "SELECT COUNT(*) AS row_count FROM equity_scanner_features "
            "WHERE batch_id = ? AND universe_key = ?",
            (batch_id, universe_key),
        )
        if not count_rows or int(count_rows[0].get("row_count") or 0) != len(
            encoded_rows
        ):
            raise RuntimeError("Scanner feature batch did not persist completely.")

        # This is the only reader-visible mutation: it happens after verification.
        execute_turso_query(
            "INSERT INTO equity_scanner_meta("
            "universe_key, active_batch_id, published_at_ist, total_symbols, stats_json"
            ") VALUES(?, ?, ?, ?, ?) ON CONFLICT(universe_key) DO UPDATE SET "
            "active_batch_id = excluded.active_batch_id, "
            "published_at_ist = excluded.published_at_ist, "
            "total_symbols = excluded.total_symbols, stats_json = excluded.stats_json",
            (
                universe_key,
                batch_id,
                updated_at,
                len(encoded_rows),
                stats_json,
            ),
        )
        old_batches = execute_turso_query(
            "SELECT DISTINCT batch_id FROM equity_scanner_features "
            "WHERE universe_key = ? AND batch_id != ? "
            "ORDER BY batch_id DESC LIMIT -1 OFFSET 1",
            (universe_key, batch_id),
        )
        for old in old_batches:
            execute_turso_query(
                "DELETE FROM equity_scanner_features "
                "WHERE universe_key = ? AND batch_id = ?",
                (universe_key, old["batch_id"]),
            )
        return True

    return bool(_turso_call("Turso scanner feature publication", write, False))


def read_equity_scanner_meta(universe_key: str = "ALL_NSE_BSE") -> dict[str, Any] | None:
    """Read the current snapshot pointer; the returned timestamp includes IST text."""
    if not turso_is_configured():
        with _MEMORY_SCANNER_LOCK:
            batches = _MEMORY_SCANNER_FEATURES.get(universe_key, {})
            if not batches:
                return None
            batch_id = max(batches)
            return dict(batches[batch_id]["meta"])

    def read() -> dict[str, Any] | None:
        _ensure_auxiliary_table("scanner_features")
        records = execute_turso_query(
            "SELECT universe_key, active_batch_id, published_at_ist, "
            "total_symbols, stats_json FROM equity_scanner_meta "
            "WHERE universe_key = ?",
            (universe_key,),
        )
        if not records:
            return None
        record = dict(records[0])
        record["published_at"] = _timestamp_from_db(record["published_at_ist"])
        record["stats"] = json.loads(record.get("stats_json") or "{}")
        return record

    return _turso_call("Turso scanner metadata read", read, None)


def read_equity_scanner_features(
    batch_id: str,
    universe_key: str = "ALL_NSE_BSE",
    instrument_keys: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Read a published feature batch, optionally limited to selected listings."""
    if instrument_keys is not None and not instrument_keys:
        return []
    selected_keys = (
        list(
            dict.fromkeys(
                str(key).strip().upper().replace(":", "|")
                for key in instrument_keys
                if str(key).strip()
            )
        )
        if instrument_keys is not None
        else None
    )
    if selected_keys == []:
        return []
    if not turso_is_configured():
        with _MEMORY_SCANNER_LOCK:
            batch = _MEMORY_SCANNER_FEATURES.get(universe_key, {}).get(batch_id)
            if not batch:
                return []
            return [
                dict(row)
                for row in batch["rows"]
                if selected_keys is None
                or str(row.get("instrument_key") or "").upper() in selected_keys
            ]

    def read() -> list[dict[str, Any]]:
        _ensure_auxiliary_table("scanner_features")
        stored = []
        key_batches = (
            [selected_keys[start : start + 400] for start in range(0, len(selected_keys), 400)]
            if selected_keys is not None
            else [None]
        )
        for key_batch in key_batches:
            offset = 0
            while True:
                query = (
                    "SELECT "
                    + ", ".join(_SCANNER_FEATURE_COLUMNS)
                    + " FROM equity_scanner_features WHERE batch_id = ? "
                    "AND universe_key = ?"
                )
                arguments: tuple[Any, ...] = (batch_id, universe_key)
                if key_batch is not None:
                    query += (
                        " AND instrument_key IN ("
                        + ", ".join("?" for _ in key_batch)
                        + ")"
                    )
                    arguments += tuple(key_batch)
                query += " ORDER BY instrument_key LIMIT 1000 OFFSET ?"
                arguments += (offset,)
                chunk = execute_turso_query(query, arguments)
                stored.extend(chunk)
                if len(chunk) < 1000:
                    break
                offset += 1000
        rows = []
        for source in stored:
            row = dict(source)
            row["row_payload"] = json.loads(row.pop("row_payload_json") or "{}")
            row["updated_at_epoch"] = _timestamp_from_db(row["updated_at"])
            rows.append(row)
        return rows

    return _turso_call("Turso scanner features read", read, [])


def read_equity_scanner_features_with_enrichment(
    batch_id: str,
    universe_key: str,
    instrument_keys: Sequence[str],
    enrichment_cache_candidates: Sequence[tuple[str, str]],
) -> list[dict[str, Any]]:
    """Compatibility wrapper; Stage 3 enrichment is embedded in feature payloads."""
    del enrichment_cache_candidates
    return read_equity_scanner_features(batch_id, universe_key, list(instrument_keys))


def acquire_pipeline_job(
    job_key: str, owner: str, now: float, expires_at: float
) -> bool | None:
    """Acquire one shared pipeline lease and record its current run."""
    acquired = acquire_pipeline_lease(
        f"pipeline_job:{job_key}", owner, now, expires_at
    )
    if acquired is not True:
        return acquired

    def record() -> bool:
        _ensure_auxiliary_table("pipeline_jobs")
        timestamp = _timestamp_for_db(now)
        execute_turso_query(
            "INSERT INTO pipeline_jobs("
            "job_key, owner, status, started_at, updated_at, finished_at, error"
            ") VALUES(?, ?, 'RUNNING', ?, ?, NULL, NULL) "
            "ON CONFLICT(job_key) DO UPDATE SET owner = excluded.owner, "
            "status = 'RUNNING', started_at = excluded.started_at, "
            "updated_at = excluded.updated_at, finished_at = NULL, error = NULL",
            (job_key, owner, timestamp, timestamp),
        )
        return True

    result = _turso_call("Turso pipeline job start", record, False)
    if not result:
        release_pipeline_lease(f"pipeline_job:{job_key}", owner)
    return bool(result)


def finish_pipeline_job(
    job_key: str,
    owner: str,
    *,
    finished_at: float,
    error: str | None = None,
) -> None:
    def finish() -> None:
        _ensure_auxiliary_table("pipeline_jobs")
        timestamp = _timestamp_for_db(finished_at)
        execute_turso_query(
            "UPDATE pipeline_jobs SET status = ?, updated_at = ?, finished_at = ?, "
            "error = ? WHERE job_key = ? AND owner = ?",
            (
                "FAILED" if error else "COMPLETED",
                timestamp,
                timestamp,
                error[:1000] if error else None,
                job_key,
                owner,
            ),
        )

    _turso_call("Turso pipeline job finish", finish, None)
    release_pipeline_lease(f"pipeline_job:{job_key}", owner)
