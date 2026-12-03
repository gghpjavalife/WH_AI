"""Turso-backed cache for the selected-universe pipeline stages."""

from __future__ import annotations

import json
import math
import threading
import time
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal
from uuid import uuid4

from core.logging import log_failure
from services.cloud import execute_turso_query, turso_is_configured

StageCache = Literal["universe", "live_pulse", "technical_screen", "stock_enrichment"]

_TABLES: dict[StageCache, str] = {
    "universe": "equity_universe",
    "live_pulse": "equity_live_pulse",
    "technical_screen": "equity_technical_screen",
    "stock_enrichment": "equity_stock_enrichment",
}
_STAGE_COLUMNS: dict[StageCache, tuple[str, str, str]] = {
    "universe": (
        "selection_key",
        "universe_snapshot_json",
        "updated_at",
    ),
    "live_pulse": (
        "instrument_set_key",
        "quote_snapshot_json",
        "fetched_at",
    ),
    "technical_screen": (
        "decision_key",
        "technical_decision_json",
        "computed_at",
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
    "scanner_snapshots": (
        "CREATE TABLE IF NOT EXISTS equity_scanner_batches ("
        "batch_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, "
        "row_count INTEGER NOT NULL, status TEXT NOT NULL)"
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
    "scanner_snapshots": {},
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
        legacy_table = f"{table}_cache"
        legacy_columns = {
            str(column["name"])
            for column in execute_turso_query(f"PRAGMA table_info({legacy_table})")
        }
        _drop_readable_timestamp_column(
            legacy_table, "fetched_at_readable", legacy_columns
        )
        _format_existing_numeric_timestamps(
            legacy_table, ("fetched_at",), legacy_columns
        )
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
            "scanner_snapshots": "equity_scanner_batches",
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
            "scanner_snapshots": (),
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
                "scanner_snapshots": (),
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
            "scanner_snapshots": "batch_id",
            "scanner_features": "universe_key",
            "pipeline_jobs": "job_key",
        }[name]
        execute_turso_query(
            f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_{key_column} "
            f"ON {table}({key_column})"
        )
        if name == "scanner_snapshots":
            execute_turso_query(
                "CREATE TABLE IF NOT EXISTS equity_scanner_active ("
                "singleton_id INTEGER PRIMARY KEY CHECK(singleton_id = 1), "
                "batch_id TEXT NOT NULL, published_at TEXT NOT NULL)"
            )
            execute_turso_query(
                "CREATE TABLE IF NOT EXISTS equity_scanner_rows ("
                "batch_id TEXT NOT NULL, instrument_key TEXT NOT NULL, "
                "symbol TEXT NOT NULL, exchange TEXT NOT NULL, "
                "payload_json TEXT NOT NULL, "
                "PRIMARY KEY(batch_id, instrument_key))"
            )
            execute_turso_query(
                "CREATE INDEX IF NOT EXISTS idx_equity_scanner_rows_batch "
                "ON equity_scanner_rows(batch_id)"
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
                "positive_checks INTEGER, horizon_tag TEXT, "
                "is_locked INTEGER NOT NULL DEFAULT 0, "
                "row_payload_json TEXT NOT NULL, updated_at TEXT NOT NULL, "
                "PRIMARY KEY(batch_id, instrument_key))"
            )
            execute_turso_query(
                "CREATE INDEX IF NOT EXISTS idx_equity_scanner_features_batch "
                "ON equity_scanner_features(batch_id, universe_key)"
            )
        _READY_TABLES.add(name)


def _read_legacy_payload(stage: StageCache, cache_key: str) -> dict[str, Any] | None:
    legacy_table = f"{_TABLES[stage]}_cache"
    exists = execute_turso_query(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
        (legacy_table,),
    )
    if not exists:
        return None
    rows = execute_turso_query(
        f"SELECT payload_json, fetched_at FROM {legacy_table} WHERE cache_key = ?",
        (cache_key,),
    )
    if not rows:
        return None
    payload = json.loads(rows[0]["payload_json"])
    if not isinstance(payload, dict):
        return None
    return {
        "payload": payload,
        "fetched_at": _timestamp_from_db(rows[0]["fetched_at"]),
    }


def _read_legacy_payloads(
    stage: StageCache, cache_keys: list[str]
) -> dict[str, dict[str, Any]]:
    if not cache_keys:
        return {}
    legacy_table = f"{_TABLES[stage]}_cache"
    exists = execute_turso_query(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?",
        (legacy_table,),
    )
    if not exists:
        return {}
    output = {}
    for start in range(0, len(cache_keys), 100):
        batch = cache_keys[start : start + 100]
        rows = execute_turso_query(
            f"SELECT cache_key, payload_json, fetched_at FROM {legacy_table} "
            f"WHERE cache_key IN ({','.join('?' for _ in batch)})",
            tuple(batch),
        )
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
                fetched_at = _timestamp_from_db(row["fetched_at"])
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict):
                output[str(row["cache_key"])] = {
                    "payload": payload,
                    "fetched_at": fetched_at,
                }
    return output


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
            legacy = _read_legacy_payload("universe", f"fundamentals:{symbol}")
            if legacy is None:
                return None
            payload = legacy["payload"]
            payload["updated_at"] = legacy["fetched_at"]
            upsert_fundamental_record(payload)
            return payload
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
        legacy_exists = execute_turso_query(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'equity_universe_cache'"
        )
        if legacy_exists:
            legacy_rows = execute_turso_query(
                "SELECT cache_key, payload_json, fetched_at FROM equity_universe_cache "
                "WHERE cache_key LIKE ?",
                ("fundamentals:%",),
            )
            known = {record["symbol"] for record in output}
            for row in legacy_rows:
                try:
                    payload = json.loads(row["payload_json"])
                    symbol = str(payload["symbol"])
                    if symbol in known:
                        continue
                    payload["updated_at"] = _timestamp_from_db(row["fetched_at"])
                    upsert_fundamental_record(payload)
                    output.append(payload)
                    known.add(symbol)
                except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                    continue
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
            legacy = _read_legacy_payload(
                "technical_screen", f"history:{instrument_key}"
            )
            if legacy is None:
                return None
            payload = legacy["payload"]
            upsert_daily_equity_history(instrument_key, payload)
            return payload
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

    records = _turso_call("Turso daily history batch read", read, {})
    missing = [
        instrument_key
        for instrument_key in instrument_keys
        if instrument_key not in records
    ]
    if missing and turso_is_configured():
        try:
            legacy_records = _read_legacy_payloads(
                "technical_screen",
                [f"history:{instrument_key}" for instrument_key in missing],
            )
        except Exception as error:
            log_failure("Turso legacy daily history batch read", error)
            legacy_records = {}
        for instrument_key in missing:
            legacy = legacy_records.get(f"history:{instrument_key}")
            if legacy is not None:
                records[instrument_key] = legacy["payload"]
    return records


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

        missing = [key for key in keys if key not in records]
        if missing:
            legacy = _read_legacy_payloads(
                "technical_screen",
                [f"history:{key}" for key in missing],
            )
            for key in missing:
                payload = legacy.get(f"history:{key}", {}).get("payload")
                if not isinstance(payload, dict):
                    continue
                candles = payload.get("candles")
                candles = candles if isinstance(candles, list) else []
                last_synced_date = payload.get("last_synced_date") or (
                    candles[-1].get("trade_date")
                    if candles and isinstance(candles[-1], dict)
                    else None
                )
                records[key] = {
                    "last_synced_date": last_synced_date,
                    "bar_count": int(payload.get("bar_count") or len(candles)),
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
            legacy = _read_legacy_payload(
                "technical_screen", f"ai_thesis:{cache_key}"
            )
            if legacy is None:
                return None
            thesis = dict(legacy["payload"])
            instrument_key = str(thesis.pop("instrument_key", "UNKNOWN"))
            upsert_ai_thesis(
                cache_key, instrument_key, thesis, legacy["fetched_at"]
            )
            return {"payload": thesis, "created_at": legacy["fetched_at"]}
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
        try:
            legacy = _read_legacy_payload(stage, cache_key)
        except Exception as error:
            log_failure("Turso legacy stage cache migration", error)
            return None
        if legacy is None:
            return None
        write_stage_cache(
            stage, cache_key, legacy["payload"], legacy["fetched_at"]
        )
        return legacy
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
    """Persist a complete scanner batch, then atomically switch its active pointer."""
    if not turso_is_configured():
        return False
    normalized_rows: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for row in rows:
        instrument_key = str(row.get("instrument_key") or "").strip().upper()
        symbol = str(row.get("symbol") or "").strip().upper()
        exchange = str(row.get("exchange") or "").strip().upper()
        if not instrument_key or not symbol or exchange not in {"NSE", "BSE"}:
            raise ValueError("Scanner snapshot rows require a key, symbol, and exchange.")
        if instrument_key in seen_keys:
            continue
        seen_keys.add(instrument_key)
        payload = _json_safe(row.get("payload") or {})
        if not isinstance(payload, dict):
            raise ValueError("Scanner snapshot payloads must be JSON objects.")
        normalized_rows.append(
            {
                "instrument_key": instrument_key,
                "symbol": symbol,
                "exchange": exchange,
                "payload": payload,
            }
        )

    def write() -> bool:
        _ensure_auxiliary_table("scanner_snapshots")
        created_at = _timestamp_for_db(published_at)
        execute_turso_query(
            "INSERT INTO equity_scanner_batches(batch_id, created_at, row_count, status) "
            "VALUES(?, ?, ?, 'BUILDING') ON CONFLICT(batch_id) DO UPDATE SET "
            "created_at = excluded.created_at, row_count = excluded.row_count, "
            "status = 'BUILDING'",
            (batch_id, created_at, len(normalized_rows)),
        )
        execute_turso_query(
            "DELETE FROM equity_scanner_rows WHERE batch_id = ?", (batch_id,)
        )
        for start in range(0, len(normalized_rows), 500):
            batch = normalized_rows[start : start + 500]
            execute_turso_query(
                "INSERT INTO equity_scanner_rows("
                "batch_id, instrument_key, symbol, exchange, payload_json) "
                "SELECT ?, json_extract(value, '$.instrument_key'), "
                "json_extract(value, '$.symbol'), json_extract(value, '$.exchange'), "
                "json_extract(value, '$.payload') FROM json_each(?)",
                (
                    batch_id,
                    json.dumps(batch, separators=(",", ":"), allow_nan=False),
                ),
            )
        execute_turso_query(
            "UPDATE equity_scanner_batches SET status = 'PUBLISHED' "
            "WHERE batch_id = ?",
            (batch_id,),
        )
        # Readers see either the old complete batch or this complete batch.
        execute_turso_query(
            "INSERT INTO equity_scanner_active(singleton_id, batch_id, published_at) "
            "VALUES(1, ?, ?) ON CONFLICT(singleton_id) DO UPDATE SET "
            "batch_id = excluded.batch_id, published_at = excluded.published_at",
            (batch_id, created_at),
        )
        execute_turso_query(
            "DELETE FROM equity_scanner_rows WHERE batch_id NOT IN ("
            "SELECT batch_id FROM equity_scanner_batches "
            "WHERE status = 'PUBLISHED' ORDER BY created_at DESC LIMIT 2)"
        )
        execute_turso_query(
            "DELETE FROM equity_scanner_batches WHERE batch_id NOT IN ("
            "SELECT batch_id FROM equity_scanner_batches "
            "WHERE status = 'PUBLISHED' ORDER BY created_at DESC LIMIT 2)"
        )
        return True

    return bool(_turso_call("Turso equity scanner snapshot publication", write, False))


def read_equity_scanner_snapshot() -> dict[str, Any] | None:
    """Return the active producer-published listing set without provider requests."""
    if not turso_is_configured():
        return None

    def read() -> dict[str, Any] | None:
        _ensure_auxiliary_table("scanner_snapshots")
        active = execute_turso_query(
            "SELECT a.batch_id, a.published_at, b.row_count "
            "FROM equity_scanner_active a JOIN equity_scanner_batches b "
            "ON b.batch_id = a.batch_id WHERE a.singleton_id = 1"
        )
        if not active:
            return None

        def batch_rows(batch_id: str) -> list[dict[str, Any]]:
            stored_rows = execute_turso_query(
                "SELECT instrument_key, symbol, exchange, payload_json "
                "FROM equity_scanner_rows WHERE batch_id = ? "
                "ORDER BY exchange, symbol, instrument_key",
                (batch_id,),
            )
            output = []
            for row in stored_rows:
                payload = json.loads(row["payload_json"])
                if isinstance(payload, dict):
                    output.append(
                        {
                            "instrument_key": str(row["instrument_key"]),
                            "symbol": str(row["symbol"]),
                            "exchange": str(row["exchange"]),
                            "payload": payload,
                        }
                    )
            return output

        selected = active[0]
        batch_id = str(selected["batch_id"])
        expected_count = int(selected["row_count"])
        output = batch_rows(batch_id)
        if len(output) != expected_count:
            previous = execute_turso_query(
                "SELECT batch_id, created_at, row_count "
                "FROM equity_scanner_batches WHERE status = 'PUBLISHED' "
                "AND batch_id != ? ORDER BY created_at DESC LIMIT 1",
                (batch_id,),
            )
            if not previous:
                return None
            selected = previous[0]
            batch_id = str(selected["batch_id"])
            expected_count = int(selected["row_count"])
            output = batch_rows(batch_id)
            if len(output) != expected_count:
                return None
            published_at = selected["created_at"]
        else:
            published_at = selected["published_at"]
        return {
            "batch_id": batch_id,
            "published_at": _timestamp_from_db(published_at),
            "row_count": expected_count,
            "rows": output,
        }

    return _turso_call("Turso equity scanner snapshot read", read, None)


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
            query += " ORDER BY ticker, instrument_key"
            stored.extend(execute_turso_query(query, arguments))
        rows = []
        for source in stored:
            row = dict(source)
            row["row_payload"] = json.loads(row.pop("row_payload_json") or "{}")
            row["updated_at_epoch"] = _timestamp_from_db(row["updated_at"])
            rows.append(row)
        return rows

    return _turso_call("Turso scanner features read", read, [])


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
