import gzip
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from services import stage0_bootstrap as stage0


class Stage0Tests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "stage0.sqlite3"
        stage0._memory_records.clear()
        stage0._bootstrap_memory_lease = None
        stage0._fundamentals_priority.clear()
        self.turso_patch = patch.object(stage0, "turso_is_configured", return_value=False)
        self.turso_patch.start()
        self.addCleanup(self.turso_patch.stop)
        self.addCleanup(self.temporary_directory.cleanup)

    def test_upstox_master_is_gunzipped_filtered_and_normalized(self):
        rows = [
            {
                "segment": "NSE_EQ",
                "instrument_type": "EQ",
                "instrument_key": "NSE_EQ|INE000A01001",
                "trading_symbol": "ABC",
                "name": "ABC Limited",
                "isin": "INE000A01001",
            },
            {
                "segment": "BSE_EQ",
                "instrument_type": "EQ",
                "instrument_key": "BSE_EQ|INE000A01001",
                "trading_symbol": "ABC",
                "name": "ABC Limited",
                "isin": "INE000A01001",
            },
            {
                "segment": "BSE_EQ",
                "instrument_type": "EQ",
                "instrument_key": "BSE_EQ|NA",
                "trading_symbol": "INVALID",
                "isin": "NA",
            },
            {
                "segment": "NSE_EQ",
                "instrument_type": "EQ",
                "instrument_key": "NSE_EQ|INE000A0100X",
                "trading_symbol": "INVALID",
                "isin": "INE000A0100X",
            },
            {
                "segment": "NSE_FO",
                "instrument_type": "EQ",
                "instrument_key": "NSE_FO|ABC",
                "trading_symbol": "ABC",
            },
            {
                "segment": "NSE_EQ",
                "instrument_type": "FUT",
                "instrument_key": "NSE_EQ|ABC-FUT",
                "trading_symbol": "ABC",
            },
        ]
        response = SimpleNamespace(
            content=gzip.compress(json.dumps(rows).encode("utf-8")),
            raise_for_status=lambda: None,
        )
        with patch.object(stage0, "_retry_after_rate_limit", side_effect=lambda op, **_: op()):
            actual = stage0.fetch_upstox_universe(get=lambda *args, **kwargs: response)

        self.assertEqual([row["symbol"] for row in actual], ["ABC", "ABC.BO"])
        self.assertEqual(actual[0]["instrument_key"], "NSE_EQ|INE000A01001")

    def test_upstox_master_tags_fno_equities_by_underlying_isin_and_symbol(self):
        rows = [
            {
                "segment": "NSE_EQ",
                "instrument_type": "EQ",
                "instrument_key": "NSE_EQ|INE000A01001",
                "trading_symbol": "ABC",
                "isin": "INE000A01001",
            },
            {
                "segment": "NSE_EQ",
                "instrument_type": "EQ",
                "instrument_key": "NSE_EQ|INE000A01002",
                "trading_symbol": "XYZ",
                "isin": "INE000A01002",
            },
            {
                "segment": "NSE_FO",
                "instrument_type": "OPTSTK",
                "underlying_type": "EQUITY",
                "underlying_isin": "INE000A01001",
            },
            {
                "segment": "NSE_FO",
                "instrument_type": "FUTSTK",
                "underlying_type": "EQUITY",
                "underlying_key": "NSE_EQ|XYZ",
            },
        ]
        response = SimpleNamespace(
            content=json.dumps(rows).encode("utf-8"),
            raise_for_status=lambda: None,
        )
        with patch.object(stage0, "_retry_after_rate_limit", side_effect=lambda op, **_: op()):
            actual = stage0.fetch_upstox_universe(get=lambda *args, **kwargs: response)

        assert [row["is_fno"] for row in actual] == [True, True]

    def test_upstox_fo_master_ce_pe_fut_rows_tag_equity_underlyings(self):
        rows = [
            {
                "segment": "NSE_EQ",
                "instrument_type": "EQ",
                "instrument_key": "NSE_EQ|INE000A01001",
                "trading_symbol": "ABC",
                "isin": "INE000A01001",
            },
            {
                "segment": "NSE_FO",
                "instrument_type": "PE",
                "underlying_type": "EQUITY",
                "underlying_symbol": "ABC",
                "underlying_key": "NSE_EQ|INE000A01001",
                "expiry": 4_102_444_799_000,
            },
        ]
        response = SimpleNamespace(
            content=json.dumps(rows).encode("utf-8"),
            raise_for_status=lambda: None,
        )
        with patch.object(
            stage0, "_retry_after_rate_limit", side_effect=lambda op, **_: op()
        ):
            actual = stage0.fetch_upstox_universe(
                get=lambda *args, **kwargs: response
            )

        assert len(actual) == 1
        assert actual[0]["symbol"] == "ABC"
        assert actual[0]["is_fno"] is True

    def test_scheduled_fundamentals_refresh_checks_turso_records_in_one_read(self):
        now = time.time()
        symbols = ["ABC", "XYZ"]
        records = [
            {"symbol": symbol, "status": "COMPLETED", "last_updated": now}
            for symbol in symbols
        ]
        with (
            patch.object(stage0, "turso_is_configured", return_value=True),
            patch.object(stage0, "read_fundamental_records", return_value=records) as read,
            patch.object(
                stage0,
                "_read_record",
                side_effect=AssertionError("Turso fundamentals should be read in bulk."),
            ),
            patch.object(
                stage0,
                "get_fundamental_snapshots",
                return_value={symbol: {} for symbol in symbols},
            ),
        ):
            refreshed = stage0.refresh_fundamentals_for_symbols(symbols)

        assert refreshed == len(symbols)
        read.assert_called_once_with()

    def test_fundamental_read_returns_week_old_data_during_refresh(self):
        old_timestamp = time.time() - 8 * 24 * 60 * 60
        record = {
            "symbol": "ABC",
            "status": "IN_PROGRESS",
            "last_updated": old_timestamp,
            "data": {"financialData": {"returnOnEquity": {"raw": 0.12}}},
        }
        with (
            patch.object(stage0, "turso_is_configured", return_value=True),
            patch.object(stage0, "read_fundamental_records", return_value=[record]),
            patch.object(stage0, "_read_record", return_value=record),
        ):
            snapshots = stage0.get_fundamental_snapshots(["ABC"])
            snapshot = stage0.get_fundamental_snapshot("ABC")

        assert snapshots["ABC"]["financialData"]["returnOnEquity"]["raw"] == 0.12
        assert snapshot == snapshots["ABC"]

    def test_bse_master_augments_the_shared_universe_without_duplicate_isins(self):
        upstream = [
            {
                "symbol": "ABC.BO",
                "segment": "BSE_EQ",
                "instrument_key": "BSE_EQ|INE000A01001",
                "isin": "INE000A01001",
            },
            {
                "symbol": "ABC",
                "segment": "NSE_EQ",
                "instrument_key": "NSE_EQ|INE000A01001",
                "isin": "INE000A01001",
            },
        ]
        bse_master = pd.DataFrame(
            [
                {
                    "Symbol": "ABC.BO",
                    "Ticker": "ABC",
                    "Company": "ABC Limited",
                    "ISIN": "INE000A01001",
                    "Code": "500001",
                    "Exchange": "BSE",
                },
                {
                    "Symbol": "NEWCO.BO",
                    "Ticker": "NEWCO",
                    "Company": "NewCo Limited",
                    "ISIN": "INE000A01002",
                    "Code": "500002",
                    "Exchange": "BSE",
                },
                {
                    "Symbol": "NOISIN.BO",
                    "Ticker": "NOISIN",
                    "Company": "Invalid ISIN",
                    "ISIN": "NA",
                    "Code": "500003",
                    "Exchange": "BSE",
                },
                {
                    "Symbol": "BADISIN.BO",
                    "Ticker": "BADISIN",
                    "Company": "Malformed ISIN",
                    "ISIN": "INE000A0100X",
                    "Code": "500004",
                    "Exchange": "BSE",
                },
            ]
        )

        result = stage0._augment_bse_listings(
            [
                *upstream,
                {
                    "symbol": "INVALID.BO",
                    "segment": "BSE_EQ",
                    "instrument_key": "BSE_EQ|NA",
                    "isin": "NA",
                },
            ],
            bse_master,
        )

        self.assertEqual(len(result), 3)
        self.assertNotIn("BSE_EQ|NA", [row["instrument_key"] for row in result])
        added = result[-1]
        self.assertEqual(added["symbol"], "NEWCO.BO")
        self.assertEqual(added["instrument_key"], "BSE_EQ|INE000A01002")
        self.assertEqual(added["exchange_token"], "500002")
        self.assertEqual(added["segment"], "BSE_EQ")

    def test_bootstrap_persists_bse_fallback_listings(self):
        bse_master = pd.DataFrame(
            [
                {
                    "Symbol": "NEWCO.BO",
                    "Ticker": "NEWCO",
                    "Company": "NewCo Limited",
                    "ISIN": "INE000A01002",
                    "Code": "500002",
                    "Exchange": "BSE",
                }
            ]
        )
        with (
            patch.object(
                stage0,
                "fetch_upstox_universe",
                side_effect=OSError("Upstox master unavailable"),
            ),
            patch.object(stage0, "fetch_bse_equity_master", return_value=bse_master),
            patch.object(stage0, "_renew_bootstrap_lease"),
            patch.object(stage0, "fetch_macro_anchors", return_value={}),
            patch.object(stage0, "_save_bootstrap") as save,
            patch.object(stage0, "_release_bootstrap_lease"),
        ):
            stage0._refresh_bootstrap("owner")

        saved_universe = save.call_args.args[0]
        self.assertEqual(saved_universe[0]["instrument_key"], "BSE_EQ|INE000A01002")

    def test_macro_extraction_keeps_all_anchor_keys(self):
        columns = pd.MultiIndex.from_product(
            [stage0.MACRO_SYMBOLS, ["Close"]], names=["Ticker", "Price"]
        )
        frame = pd.DataFrame(
            [[100.0, 200.0, 83.0, 70.0, 2200.0]],
            columns=columns,
            index=pd.to_datetime(["2026-11-14"]),
        )
        fake_yfinance = SimpleNamespace(download=lambda **_: frame)
        with patch.dict("sys.modules", {"yfinance": fake_yfinance}):
            macro = stage0._download_macro()

        self.assertEqual(set(macro), set(stage0.MACRO_SYMBOLS))
        self.assertEqual(macro["^NSEI"]["close"], 200.0)
        self.assertEqual(macro["GC=F"]["observed_at"], "2026-11-14T00:00:00")

    def test_server_cache_persists_universe_macro_and_ttl(self):
        universe = [{"symbol": "ABC", "segment": "NSE_EQ"}]
        macro = {"^NSEI": {"close": 200.0, "observed_at": "2026-11-14"}}
        with patch.object(stage0, "enqueue_fundamentals"), patch.object(
            stage0, "start_fundamentals_worker"
        ):
            stage0._save_bootstrap(universe, macro)
        cached = stage0.read_stage0_cache()

        self.assertIsNotNone(cached)
        assert cached is not None
        self.assertEqual(cached["universe"], universe)
        self.assertEqual(cached["macro"], macro)
        self.assertTrue(stage0.stage0_cache_is_fresh(cached))
        self.assertFalse(
            stage0.stage0_cache_is_fresh(cached, now=cached["updated_at"] + 43_201)
        )
        self.assertFalse(
            stage0.stage0_cache_is_fresh(cached, now=cached["updated_at"] - 1)
        )

    def test_bootstrap_refresh_writes_latest_database_timestamp_with_stale_macro(self):
        existing = {
            "macro": {"^NSEI": {"close": 200.0}},
            "macro_updated_at": 1_000.0,
        }
        with (
            patch.object(stage0, "time") as clock,
            patch.object(stage0, "read_stage0_cache", return_value=existing),
            patch.object(stage0, "_write_record") as write_record,
            patch.object(stage0, "enqueue_fundamentals"),
            patch.object(stage0, "start_fundamentals_worker"),
        ):
            clock.time.return_value = 2_000.0
            stage0._save_bootstrap(
                [{"symbol": "ABC"}],
                {"^NSEI": {"close": 300.0}},
                macro_updated_at=1_000.0,
            )

        payload = write_record.call_args.args[1]
        self.assertEqual(payload["updated_at"], 1_000.0)
        self.assertEqual(payload["universe_updated_at"], 2_000.0)
        self.assertEqual(write_record.call_args.args[2], 2_000.0)
        self.assertEqual(payload["macro"], existing["macro"])

    def test_memory_lease_allows_only_one_concurrent_bootstrap_refresh(self):
        first_owner = stage0._acquire_bootstrap_lease()

        self.assertIsNotNone(first_owner)
        self.assertIsNone(stage0._acquire_bootstrap_lease())
        stage0._release_bootstrap_lease(first_owner)
        self.assertIsNotNone(stage0._acquire_bootstrap_lease())

    def test_fundamentals_queue_batches_and_missing_values_are_pending(self):
        universe = [
            {"symbol": f"STOCK{i}", "instrument_key": f"NSE_EQ|ISIN{i}"}
            for i in range(20)
        ]
        self.assertEqual(stage0.enqueue_fundamentals(universe), 20)
        self.assertIsNone(stage0.get_fundamental_snapshot("STOCK0"))
        self.assertEqual(stage0.get_fundamentals_status("STOCK0"), "PENDING")

        batch = stage0._next_fundamentals_batch()
        self.assertEqual(len(batch), stage0.FUNDAMENTALS_BATCH_SIZE)
        stage0._save_fundamentals_batch(
            batch,
            {
                "STOCK0.NS": {
                    "financialData": {
                        "returnOnEquity": {"raw": 0.12},
                        "freeCashflow": {"raw": 1234},
                    },
                    "defaultKeyStatistics": {"mostRecentQuarter": 123},
                    "summaryProfile": {
                        "sector": "Financial Services",
                        "industry": "Commercial Banks",
                    },
                    "calendarEvents": {},
                }
            },
        )

        self.assertEqual(stage0.get_fundamentals_status("STOCK0"), "COMPLETED")
        self.assertEqual(
            stage0.get_fundamental_snapshot("STOCK0")["financialData"][
                "returnOnEquity"
            ]["raw"],
            0.12,
        )
        self.assertEqual(
            stage0.get_fundamental_snapshot("STOCK0")["summaryProfile"]["industry"],
            "Commercial Banks",
        )
        self.assertEqual(stage0.get_fundamentals_status("STOCK9"), "PENDING")

    def test_selected_symbols_are_processed_before_the_rest_of_the_universe(self):
        stage0.enqueue_fundamentals(
            [
                {
                    "symbol": f"STOCK{i:02d}",
                    "instrument_key": f"NSE_EQ|ISIN{i:02d}",
                }
                for i in range(20)
            ]
        )
        with patch.object(stage0, "start_fundamentals_worker") as start_worker:
            queued = stage0.prioritize_fundamentals(
                ["STOCK19.NS", "STOCK18"]
            )

        batch = stage0._next_fundamentals_batch()

        self.assertEqual(queued, 2)
        self.assertEqual(
            batch[:2],
            [
                ("STOCK19", "NSE_EQ|ISIN19"),
                ("STOCK18", "NSE_EQ|ISIN18"),
            ],
        )
        self.assertEqual(
            stage0._read_record("fundamentals:STOCK19")["instrument_key"],
            "NSE_EQ|ISIN19",
        )
        start_worker.assert_called_once_with()

    def test_completed_fundamentals_are_requeued_after_their_refresh_ttl(self):
        stage0.enqueue_fundamentals([{"symbol": "ABC"}])
        batch = stage0._next_fundamentals_batch()
        stage0._save_fundamentals_batch(batch, {"ABC.NS": {}})
        record = stage0._read_record("fundamentals:ABC")
        record["last_updated"] = (
            stage0.time.time() - stage0.FUNDAMENTALS_TTL_SECONDS - 1
        )
        stage0._write_record("fundamentals:ABC", record)

        self.assertEqual(stage0.enqueue_fundamentals([{"symbol": "ABC"}]), 1)
        self.assertEqual(stage0.get_fundamentals_status("ABC"), "PENDING")
        self.assertEqual(stage0.get_fundamental_snapshot("ABC"), record["data"])

    def test_enqueue_does_not_reset_active_fundamentals_work_or_retry_backoff(self):
        now = stage0.time.time()
        stage0._write_record(
            "fundamentals:ACTIVE",
            {
                "symbol": "ACTIVE",
                "status": "IN_PROGRESS",
                "lease_until": now + 300,
                "lease_owner": "active-worker",
            },
            now,
        )
        stage0._write_record(
            "fundamentals:RETRY",
            {
                "symbol": "RETRY",
                "status": "PENDING",
                "retry_after": now + 60,
                "error": "Provider backoff",
            },
            now,
        )

        queued = stage0.enqueue_fundamentals(
            [{"symbol": "ACTIVE"}, {"symbol": "RETRY"}]
        )

        self.assertEqual(queued, 0)
        active = stage0._read_record("fundamentals:ACTIVE")
        retry = stage0._read_record("fundamentals:RETRY")
        self.assertEqual(active["lease_owner"], "active-worker")
        self.assertEqual(active["status"], "IN_PROGRESS")
        self.assertEqual(retry["retry_after"], now + 60)
        self.assertEqual(retry["error"], "Provider backoff")

    def test_fundamental_reads_retain_values_from_the_previous_local_cache(self):
        connection = sqlite3.connect(self.database)
        try:
            connection.execute(
                "CREATE TABLE fundamentals_queue ("
                "symbol TEXT PRIMARY KEY, status TEXT, data_json TEXT)"
            )
            connection.execute(
                "INSERT INTO fundamentals_queue(symbol, status, data_json) "
                "VALUES(?, ?, ?)",
                ("ABC", "COMPLETED", '{"summaryProfile":{"sector":"Energy"}}'),
            )
            connection.commit()
        finally:
            connection.close()

        with (
            patch.object(stage0, "turso_is_configured", return_value=True),
            patch.object(stage0, "read_fundamental_records", return_value=[]),
            patch.object(stage0, "LEGACY_STAGE0_DB_PATH", self.database),
        ):
            fundamentals = stage0.get_fundamental_snapshots(["ABC", "MISSING"])

        self.assertEqual(
            fundamentals,
            {"ABC": {"summaryProfile": {"sector": "Energy"}}},
        )

    def test_rate_limited_batch_is_returned_to_resumable_queue(self):
        stage0.enqueue_fundamentals([{"symbol": "ABC"}])
        sleeps = []

        def rate_limited(_batch):
            raise RuntimeError("HTTP 429 Too Many Requests")

        with patch.object(stage0, "_fundamentals_next_wake_at", return_value=None):
            stage0._run_fundamentals_queue(
                fetch_batch=rate_limited,
                sleep=sleeps.append,
            )

        self.assertEqual(stage0.get_fundamentals_status("ABC"), "PENDING")
        self.assertIsNone(stage0.get_fundamental_snapshot("ABC"))
        self.assertEqual(sleeps, [stage0.RATE_LIMIT_PAUSE_SECONDS])
        record = stage0._read_record("fundamentals:ABC")
        self.assertGreater(record["retry_after"], stage0.time.time())
        self.assertFalse(self.database.exists())

    def test_scanner_master_deduplicates_isin_and_prefers_nse(self):
        frame = stage0.universe_frame(
            [
                {
                    "symbol": "ABC.BO",
                    "name": "ABC Ltd",
                    "isin": "INE000A01001",
                    "segment": "BSE_EQ",
                    "instrument_key": "BSE_EQ|INE000A01001",
                },
                {
                    "symbol": "ABC",
                    "name": "ABC Ltd",
                    "isin": "INE000A01001",
                    "segment": "NSE_EQ",
                    "instrument_key": "NSE_EQ|INE000A01001",
                },
            ]
        )

        self.assertEqual(frame["Symbol"].tolist(), ["ABC"])
        self.assertEqual(frame["Exchange"].tolist(), ["NSE"])
        self.assertEqual(
            frame["Instrument_Key"].tolist(), ["NSE_EQ|INE000A01001"]
        )

    def test_stage0_browser_storage_bridge_is_removed(self):
        component_path = (
            Path(__file__).parents[1]
            / "src"
            / "ui"
            / "components"
            / "indexeddb_storage"
            / "index.html"
        )
        component = component_path.read_text(encoding="utf-8")

        self.assertNotIn("localStorage", component)
        self.assertNotIn("stage0_hydrate", component)
        self.assertNotIn("GGHP_LocalStore", component)


if __name__ == "__main__":
    unittest.main()
