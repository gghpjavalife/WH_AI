from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import sqlite3
import time
from unittest.mock import patch
from urllib.parse import quote

import pandas as pd
import pytest

from services import (
    equity_history_backfill_job as backfill_job,
    stage0_history_sync as history_sync,
)


FIXED_NOW = datetime.fromisoformat("2026-11-13T18:00:00+05:30")
TARGET = date(2026, 11, 13)
NSE_KEY = "NSE_EQ|INE002A01018"
BSE_KEY = "BSE_EQ|INE002A01018"


@pytest.fixture(autouse=True)
def isolate_memory_cache():
    history_sync._memory_history.clear()
    history_sync._memory_sync_lease = None
    with patch.object(history_sync, "turso_is_configured", return_value=False):
        yield


class FakeResponse:
    def __init__(self, status_code=200, candles=None, headers=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._candles = candles or []

    def json(self):
        return {"data": {"candles": self._candles}}


class FakeAsyncClient:
    responses = []
    requests = []
    headers_seen = None

    def __init__(self, *, headers, timeout):
        self.headers_seen = headers
        type(self).headers_seen = headers

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get(self, url):
        type(self).requests.append(url)
        if not type(self).responses:
            raise AssertionError("Unexpected history request.")
        response = type(self).responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _candle(day: date, close: int = 100):
    return [f"{day.isoformat()}T00:00:00+05:30", close - 1, close + 2, close - 2, close, 1000, 0]


def _reset_client(responses):
    FakeAsyncClient.responses = list(responses)
    FakeAsyncClient.requests = []
    FakeAsyncClient.headers_seen = None


def _noop_sleep(_delay):
    async def noop(_duration):
        return None
    return noop


def test_backfill_encodes_instrument_key_and_stores_sorted_ohlcv(tmp_path):
    candles = [_candle(TARGET - timedelta(days=1), 102), _candle(TARGET - timedelta(days=2), 101)]
    _reset_client([FakeResponse(candles=candles)])
    db_path = tmp_path / "history.sqlite3"

    with patch.object(history_sync.httpx, "AsyncClient", FakeAsyncClient):
        result = asyncio.run(
            history_sync.sync_daily_history(
                [NSE_KEY],
                "access-token",
                db_path,
                now=FIXED_NOW,
                stagger_seconds=0,
                sleep=_noop_sleep(0),
            )
        )

    assert result["synced"] == 1
    assert FakeAsyncClient.headers_seen["Authorization"] == "Bearer access-token"
    assert f"/historical-candle/{quote(NSE_KEY, safe='')}/day/" in FakeAsyncClient.requests[0]
    assert f"/{(TARGET - timedelta(days=380)).isoformat()}" in FakeAsyncClient.requests[0]
    record = history_sync._read_history(NSE_KEY)
    assert [row["trade_date"] for row in record["candles"]] == [
        "2026-11-11",
        "2026-11-12",
    ]
    assert [row["close"] for row in record["candles"]] == [101.0, 102.0]
    assert record["last_synced_date"] == "2026-11-13"
    assert not db_path.exists()


def test_history_sync_filters_malformed_instrument_keys(tmp_path):
    _reset_client([FakeResponse(candles=[_candle(TARGET)])])

    with patch.object(history_sync.httpx, "AsyncClient", FakeAsyncClient):
        result = asyncio.run(
            history_sync.sync_daily_history(
                [NSE_KEY, "BSE_EQ|NA", "NSE_EQ|INE000A0100X"],
                "access-token",
                tmp_path / "history.sqlite3",
                now=FIXED_NOW,
                stagger_seconds=0,
                sleep=_noop_sleep(0),
            )
        )

    assert result["requested"] == 1
    assert result["synced_instrument_keys"] == [NSE_KEY]
    assert len(FakeAsyncClient.requests) == 1
    assert "BSE_EQ%7CNA" not in FakeAsyncClient.requests[0]


def test_backfill_job_filters_malformed_and_mismatched_keys():
    snapshot = {
        "universe": [
            {"segment": "BSE_EQ", "instrument_key": "BSE_EQ|NA"},
            {"segment": "NSE_EQ", "instrument_key": "NSE_EQ|INE000A0100X"},
            {"segment": "BSE_EQ", "instrument_key": NSE_KEY},
            {"segment": "NSE_EQ", "instrument_key": NSE_KEY},
            {"segment": "BSE_EQ", "instrument_key": BSE_KEY},
        ]
    }

    with (
        patch.object(backfill_job, "configured_value", return_value="token"),
        patch.object(backfill_job, "read_stage0_cache", return_value=snapshot),
        patch.object(backfill_job, "sync_daily_history_sync", return_value={}) as sync,
    ):
        backfill_job.run_history_backfill()

    sync.assert_called_once_with([NSE_KEY, BSE_KEY], "token")


def test_http_400_and_404_are_skipped_when_other_symbols_sync(tmp_path):
    unsupported_keys = [
        "BSE_EQ|INE888Q01016",
        "BSE_EQ|INE067R01015",
        "BSE_EQ|INE562Q01017",
        "BSE_EQ|INE888Q01024",
        "BSE_EQ|INE123A01016",
    ]
    _reset_client(
        [
            FakeResponse(status_code=400),
            FakeResponse(status_code=400),
            FakeResponse(status_code=400),
            FakeResponse(status_code=400),
            FakeResponse(status_code=404),
            FakeResponse(candles=[_candle(TARGET)]),
        ]
    )

    with patch.object(history_sync.httpx, "AsyncClient", FakeAsyncClient):
        result = asyncio.run(
            history_sync.sync_daily_history(
                [*unsupported_keys, NSE_KEY],
                "access-token",
                tmp_path / "history.sqlite3",
                now=FIXED_NOW,
                stagger_seconds=0,
                sleep=_noop_sleep(0),
            )
        )

    assert result["synced"] == 1
    assert result["synced_instrument_keys"] == [NSE_KEY]
    assert result["skipped_instrument_keys"] == unsupported_keys
    assert result["unsupported_instrument_keys"] == unsupported_keys
    assert all(
        result["symbol_statuses"][key] == "UNSUPPORTED_SYMBOL"
        for key in unsupported_keys
    )
    assert len(FakeAsyncClient.requests) == 6


def test_latest_completed_date_uses_ist_close_and_skips_weekends():
    assert history_sync.latest_completed_ist_trading_date(
        datetime.fromisoformat("2026-11-16T10:00:00+05:30")
    ) == date(2026, 11, 13)
    assert history_sync.latest_completed_ist_trading_date(
        datetime.fromisoformat("2026-11-16T15:30:00+05:30")
    ) == date(2026, 11, 16)
    assert history_sync.latest_completed_ist_trading_date(
        datetime.fromisoformat("2026-11-15T20:00:00+05:30")
    ) == date(2026, 11, 13)


def test_incremental_delta_starts_three_days_before_checkpoint(tmp_path):
    db_path = tmp_path / "history.sqlite3"
    candles = [
        {
            "trade_date": (TARGET - timedelta(days=index)).isoformat(),
            "open": 100,
            "high": 102,
            "low": 99,
            "close": 101,
            "volume": 1000,
        }
        for index in range(history_sync.MINIMUM_HISTORY_BARS)
    ]
    history_sync._write_history(
        NSE_KEY,
        {"candles": candles, "last_synced_date": "2026-11-10"},
    )
    _reset_client([FakeResponse(candles=[_candle(TARGET, 103)])])

    with patch.object(history_sync.httpx, "AsyncClient", FakeAsyncClient):
        asyncio.run(
            history_sync.sync_daily_history(
                [NSE_KEY],
                "token",
                db_path,
                now=FIXED_NOW,
                stagger_seconds=0,
                sleep=_noop_sleep(0),
            )
        )
    assert FakeAsyncClient.requests[0].endswith("/2026-11-13/2026-11-07")


def test_fresh_checkpoint_skips_network_request(tmp_path):
    db_path = tmp_path / "history.sqlite3"
    history_sync._write_history(
        NSE_KEY,
        {"candles": [], "last_synced_date": TARGET.isoformat()},
    )
    _reset_client([])

    with patch.object(history_sync.httpx, "AsyncClient", FakeAsyncClient):
        result = asyncio.run(
            history_sync.sync_daily_history(
                [NSE_KEY], "token", db_path, now=FIXED_NOW
            )
        )
    assert result["skipped"] == 1
    assert FakeAsyncClient.requests == []
    assert not db_path.exists()


def test_turso_history_sync_reads_checkpoints_in_batches(tmp_path):
    candles = [
        {
            "trade_date": (TARGET - timedelta(days=index)).isoformat(),
            "open": 100,
            "high": 102,
            "low": 99,
            "close": 101,
            "volume": 1000,
        }
        for index in range(history_sync.MINIMUM_HISTORY_BARS)
    ]
    read_batch = {
        key: {"candles": candles, "last_synced_date": TARGET.isoformat()}
        for key in (NSE_KEY, BSE_KEY)
    }
    _reset_client([])
    with (
        patch.object(history_sync, "turso_is_configured", return_value=True),
        patch.object(history_sync, "read_daily_equity_history_states", return_value=read_batch) as read,
        patch.object(history_sync, "_acquire_lease", return_value="owner"),
        patch.object(history_sync, "_release_lease"),
        patch.object(
            history_sync,
            "_read_symbol_state",
            side_effect=AssertionError("Turso checkpoints must use batch reads."),
        ),
    ):
        result = asyncio.run(
            history_sync.sync_daily_history(
                [NSE_KEY, BSE_KEY],
                "token",
                tmp_path / "history.sqlite3",
                now=FIXED_NOW,
            )
        )

    assert result["skipped"] == 2
    read.assert_called_once_with([NSE_KEY, BSE_KEY])
    assert FakeAsyncClient.requests == []


def test_waits_for_existing_daily_history_sync_lease(tmp_path):
    sleeps = []

    async def record_sleep(delay):
        sleeps.append(delay)

    with (
        patch.object(
            history_sync,
            "_acquire_lease",
            side_effect=[None, None, "owner"],
        ),
        patch.object(
            history_sync,
            "_read_symbol_state",
            return_value=(TARGET.isoformat(), history_sync.MINIMUM_HISTORY_BARS),
        ),
        patch.object(history_sync, "_release_lease") as release,
    ):
        result = asyncio.run(
            history_sync.sync_daily_history(
                [NSE_KEY],
                "token",
                tmp_path / "history.sqlite3",
                now=FIXED_NOW,
                sleep=record_sleep,
            )
        )

    assert result["skipped"] == 1
    assert sleeps == [history_sync.LEASE_POLL_SECONDS] * 2
    release.assert_called_once_with(
        tmp_path / "history.sqlite3",
        "owner",
    )


def test_429_honors_retry_after_and_then_succeeds(tmp_path):
    _reset_client(
        [
            FakeResponse(status_code=429, headers={"Retry-After": "0"}),
            FakeResponse(candles=[_candle(TARGET)]),
        ]
    )
    sleeps = []

    async def record_sleep(delay):
        sleeps.append(delay)

    with patch.object(history_sync.httpx, "AsyncClient", FakeAsyncClient):
        result = asyncio.run(
            history_sync.sync_daily_history(
                [NSE_KEY],
                "token",
                tmp_path / "history.sqlite3",
                now=FIXED_NOW,
                stagger_seconds=0,
                sleep=record_sleep,
            )
        )
    assert result["synced"] == 1
    assert len(FakeAsyncClient.requests) == 2
    assert sleeps == [0.0]


def test_successful_symbol_checkpoint_is_skipped_when_resuming_partial_run(tmp_path):
    _reset_client(
        [
            FakeResponse(candles=[_candle(TARGET)]),
            FakeResponse(status_code=500),
        ]
    )
    db_path = tmp_path / "history.sqlite3"
    with (
        patch.object(history_sync.httpx, "AsyncClient", FakeAsyncClient),
        pytest.raises(history_sync.HistorySyncError) as error,
    ):
        asyncio.run(
            history_sync.sync_daily_history(
                [NSE_KEY, BSE_KEY],
                "token",
                db_path,
                now=FIXED_NOW,
                max_retries=0,
                stagger_seconds=0,
                sleep=_noop_sleep(0),
            )
        )
    assert error.value.completed == 1
    assert BSE_KEY in error.value.failures

    _reset_client([FakeResponse(candles=[_candle(TARGET, 105)])])
    with patch.object(history_sync.httpx, "AsyncClient", FakeAsyncClient):
        result = asyncio.run(
            history_sync.sync_daily_history(
                [NSE_KEY, BSE_KEY],
                "token",
                db_path,
                now=FIXED_NOW,
                max_retries=0,
                stagger_seconds=0,
                sleep=_noop_sleep(0),
            )
        )
    assert result["skipped_instrument_keys"] == [NSE_KEY]
    assert result["synced_instrument_keys"] == [BSE_KEY]
    assert len(FakeAsyncClient.requests) == 1


def test_stage2_loader_returns_latest_bars_ascending_and_expected_columns(tmp_path):
    db_path = tmp_path / "history.sqlite3"
    history_sync.init_history_sync(db_path)
    candles = [
        {
            "trade_date": (TARGET - timedelta(days=index)).isoformat(),
            "open": 100 + index,
            "high": 105 + index,
            "low": 99 + index,
            "close": 104 + index,
            "volume": 1000 + index,
        }
        for index in range(5)
    ]
    history_sync._store_symbol_history(db_path, NSE_KEY, candles, TARGET)

    frames = history_sync.load_cached_history_frames(
        str(db_path), [NSE_KEY], limit_bars=3
    )

    assert list(frames) == [NSE_KEY]
    assert isinstance(frames[NSE_KEY], pd.DataFrame)
    assert list(frames[NSE_KEY].columns) == ["open", "high", "low", "close", "volume"]
    assert frames[NSE_KEY]["close"].tolist() == [106, 105, 104]
    assert frames[NSE_KEY].attrs["_normalized_ohlcv"] is True


def test_stage2_loader_batches_turso_history_reads():
    keys = [f"NSE_EQ|TEST{index}" for index in range(1001)]
    batch_sizes = []

    def read_batch(batch):
        batch_sizes.append(len(batch))
        return {}

    with (
        patch.object(history_sync, "turso_is_configured", return_value=True),
        patch.object(history_sync, "read_daily_equity_histories", side_effect=read_batch),
    ):
        frames = history_sync.load_cached_history_frames(
            ":memory:", keys, limit_bars=260
        )

    assert frames == {}
    assert batch_sizes == [500, 500, 1]


def test_stage2_loader_returns_turso_history_older_than_fifteen_minutes():
    fetched_at = time.time() - 60 * 60
    candles = [
        {
            "open": 100,
            "high": 105,
            "low": 99,
            "close": 104,
            "volume": 1000,
        }
    ]
    with (
        patch.object(history_sync, "turso_is_configured", return_value=True),
        patch.object(
            history_sync,
            "read_daily_equity_histories",
            return_value={
                NSE_KEY: {
                    "candles": candles,
                    "updated_at": fetched_at,
                }
            },
        ),
    ):
        frames = history_sync.load_cached_history_frames(
            ":memory:", [NSE_KEY], limit_bars=260
        )

    assert frames[NSE_KEY]["close"].tolist() == [104]
    assert frames[NSE_KEY].attrs["updated_at"] == fetched_at


def test_stage2_loader_falls_back_to_the_previous_local_history_cache(tmp_path):
    database = tmp_path / "legacy.sqlite3"
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "CREATE TABLE daily_ohlcv_history ("
            "instrument_key TEXT, trade_date TEXT, open REAL, high REAL, "
            "low REAL, close REAL, volume INTEGER, "
            "PRIMARY KEY(instrument_key, trade_date))"
        )
        connection.execute(
            "CREATE TABLE history_sync_meta ("
            "instrument_key TEXT PRIMARY KEY, last_synced_date TEXT, "
            "bar_count INTEGER, updated_at REAL)"
        )
        connection.executemany(
            "INSERT INTO daily_ohlcv_history VALUES(?, ?, ?, ?, ?, ?, ?)",
            [
                (NSE_KEY, f"2026-11-{day:02d}", 10, 12, 9, 11, 1000)
                for day in range(1, 4)
            ],
        )
        connection.execute(
            "INSERT INTO history_sync_meta VALUES(?, ?, ?, ?)",
            (NSE_KEY, "2026-11-03", 3, 100.0),
        )
        connection.commit()
    finally:
        connection.close()

    with patch.object(history_sync, "LEGACY_STAGE0_DB_PATH", database):
        frames = history_sync.load_cached_history_frames(
            ":memory:", [NSE_KEY], limit_bars=260
        )
        legacy_record = history_sync._read_history(NSE_KEY)

    assert frames[NSE_KEY]["close"].tolist() == [11, 11, 11]
    assert frames[NSE_KEY].attrs["_normalized_ohlcv"] is True
    assert legacy_record["last_synced_date"] == "2026-11-03"
