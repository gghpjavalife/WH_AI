import unittest
from unittest.mock import patch

from services import stage_cache


class StageCacheTests(unittest.TestCase):
    def setUp(self):
        stage_cache._READY_TABLES.clear()
        stage_cache._LEGACY_STAGE_TABLES.clear()

    def test_existing_timestamp_columns_store_ist_datetime_strings(self):
        value = stage_cache._timestamp_for_db(1795874588.609)

        self.assertEqual(value, "2026-11-28 19:33:08.609+05:30")
        self.assertAlmostEqual(
            stage_cache._timestamp_from_db(value),
            1795874588.609,
            places=3,
        )

    def test_creates_business_tables_and_upserts_stage_payloads(self):
        statements = []

        def execute(statement, arguments=()):
            statements.append((statement, arguments))
            if statement.startswith("SELECT"):
                return [{"payload_json": '{"items":[1]}', "fetched_at": 123.0}]
            return []

        expected_tables = {
            "universe": "equity_universe",
            "live_pulse": "equity_live_pulse",
            "technical_screen": "equity_technical_screen",
            "stock_enrichment": "equity_stock_enrichment",
        }
        expected_columns = {
            "universe": "universe_snapshot_json",
            "live_pulse": "quote_snapshot_json",
            "technical_screen": "technical_decision_json",
            "stock_enrichment": "enrichment_json",
        }
        expected_keys = {
            "universe": "selection_key",
            "live_pulse": "instrument_set_key",
            "technical_screen": "decision_key",
            "stock_enrichment": "enrichment_key",
        }
        with (
            patch.object(stage_cache, "turso_is_configured", return_value=True),
            patch.object(stage_cache, "execute_turso_query", side_effect=execute),
        ):
            for stage, table in expected_tables.items():
                stage_cache.write_stage_cache(stage, "key", {"items": [1]}, 123.0)
                self.assertEqual(
                    stage_cache.read_stage_cache(stage, "key"),
                    {"payload": {"items": [1]}, "fetched_at": 123.0},
                )
                create_statement = next(
                    statement
                    for statement, _ in statements
                    if statement.startswith(f"CREATE TABLE IF NOT EXISTS {table}")
                )
                insert_statement = next(
                    statement
                    for statement, _ in statements
                    if statement.startswith(f"INSERT INTO {table}")
                )
                self.assertIn(expected_columns[stage], create_statement)
                self.assertIn(expected_columns[stage], insert_statement)
                self.assertIn(
                    f"ON CONFLICT({expected_keys[stage]}) DO UPDATE",
                    insert_statement,
                )
                self.assertTrue(
                    any(f"FROM {table}" in statement for statement, _ in statements)
                )

    def test_skips_cache_io_when_turso_is_not_configured(self):
        with (
            patch.object(stage_cache, "turso_is_configured", return_value=False),
            patch.object(stage_cache, "execute_turso_query") as execute,
        ):
            self.assertIsNone(stage_cache.read_stage_cache("universe", "key"))
            stage_cache.write_stage_cache("universe", "key", {"items": []}, 1.0)
        execute.assert_not_called()

    def test_batch_stage_cache_read_uses_one_parameterized_query(self):
        rows = [
            {
                "cache_key": "first",
                "payload_json": '{"status":"OK"}',
                "fetched_at": 123.0,
            },
            {
                "cache_key": "second",
                "payload_json": '{"status":"CACHED"}',
                "fetched_at": 124.0,
            },
        ]
        with (
            patch.object(stage_cache, "turso_is_configured", return_value=True),
            patch.object(stage_cache, "_ensure_table"),
            patch.object(stage_cache, "execute_turso_query", return_value=rows) as execute,
        ):
            result = stage_cache.read_stage_cache_many(
                "stock_enrichment", ["first", "second"]
            )

        self.assertEqual(result["first"]["payload"], {"status": "OK"})
        self.assertEqual(result["second"]["fetched_at"], 124.0)
        execute.assert_called_once()
        statement, arguments = execute.call_args.args
        self.assertIn("WHERE enrichment_key IN (?,?)", statement)
        self.assertEqual(arguments, ("first", "second"))

    def test_turso_failures_degrade_to_cache_misses_without_breaking_pipeline(self):
        stage_cache._READY_TABLES.clear()
        with (
            patch.object(stage_cache, "turso_is_configured", return_value=True),
            patch.object(
                stage_cache,
                "execute_turso_query",
                side_effect=RuntimeError("database unavailable"),
            ),
            patch.object(stage_cache, "log_failure"),
        ):
            self.assertIsNone(stage_cache.read_stage_cache("universe", "key"))
            self.assertEqual(stage_cache.scan_stage_cache("universe", "prefix:"), [])
            self.assertIsNone(
                stage_cache.acquire_pipeline_lease("lease:key", "owner", 1.0, 2.0)
            )
            stage_cache.release_pipeline_lease("lease:key", "owner")
            stage_cache.write_stage_cache("universe", "key", {"value": 1}, 1.0)

    def test_domain_records_use_separate_business_tables(self):
        stage_cache._READY_TABLES.clear()
        statements = []

        def execute(statement, arguments=()):
            statements.append((statement, arguments))
            return [{"lease_key": "lease"}] if "RETURNING lease_key" in statement else []

        with (
            patch.object(stage_cache, "turso_is_configured", return_value=True),
            patch.object(stage_cache, "execute_turso_query", side_effect=execute),
            patch.object(stage_cache, "log_failure"),
        ):
            stage_cache.upsert_fundamental_record(
                {"symbol": "ABC", "status": "COMPLETED", "data": {"sector": "Tech"}}
            )
            stage_cache.upsert_daily_equity_history(
                "NSE_EQ|ABC",
                {
                    "candles": [{"trade_date": "2026-01-01", "close": 10}],
                    "last_synced_date": "2026-01-01",
                },
            )
            stage_cache.acquire_pipeline_lease("stage0", "owner", 1.0, 2.0)
            stage_cache.upsert_ai_thesis(
                "thesis-key", "NSE_EQ|ABC", {"stance": "HOLD"}, 1.0
            )

        statements_text = "\n".join(statement for statement, _ in statements)
        for table in (
            "equity_fundamentals",
            "daily_equity_history",
            "equity_pipeline_leases",
            "equity_ai_theses",
        ):
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {table}", statements_text)
            self.assertIn(f"INSERT INTO {table}", statements_text)
            self.assertNotIn(f"{table}_cache", statements_text)

    def test_scanner_feature_schema_is_created_on_demand(self):
        statements = []

        def execute(statement, arguments=()):
            statements.append(statement)
            return []

        with (
            patch.object(stage_cache, "turso_is_configured", return_value=True),
            patch.object(stage_cache, "execute_turso_query", side_effect=execute),
        ):
            stage_cache._ensure_auxiliary_table("scanner_features")

        schema = "\n".join(statements)
        self.assertIn("CREATE TABLE IF NOT EXISTS equity_scanner_meta", schema)
        self.assertIn("CREATE TABLE IF NOT EXISTS equity_scanner_features", schema)
        self.assertIn("PRIMARY KEY(batch_id, instrument_key)", schema)
        self.assertIn("row_payload_json TEXT NOT NULL", schema)
        self.assertNotIn("DROP COLUMN published_at_ist", schema)

    def test_global_upstox_options_slot_retries_until_lease_expires(self):
        with (
            patch.object(stage_cache, "turso_is_configured", return_value=True),
            patch.object(
                stage_cache,
                "acquire_pipeline_lease",
                side_effect=[False, True],
            ) as acquire,
            patch.object(stage_cache.time, "sleep"),
        ):
            stage_cache.acquire_upstox_options_slot(timeout_seconds=1)

        self.assertEqual(acquire.call_count, 2)
        self.assertEqual(
            acquire.call_args.args[0],
            "rate_limit:upstox_options",
        )

    def test_batch_history_read_uses_one_legacy_lookup_for_missing_keys(self):
        statements = []

        def execute(statement, arguments=()):
            statements.append((statement, arguments))
            if "FROM daily_equity_history WHERE instrument_key IN" in statement:
                return []
            if "sqlite_master" in statement and "equity_technical_screen_cache" in arguments:
                return [{"name": "equity_technical_screen_cache"}]
            if "FROM equity_technical_screen_cache" in statement:
                return [
                    {
                        "cache_key": "history:NSE_EQ|ABC",
                        "payload_json": '{"candles":[{"close":10}]}',
                        "fetched_at": 123.0,
                    }
                ]
            return []

        with (
            patch.object(stage_cache, "turso_is_configured", return_value=True),
            patch.object(stage_cache, "_ensure_auxiliary_table"),
            patch.object(stage_cache, "execute_turso_query", side_effect=execute),
        ):
            histories = stage_cache.read_daily_equity_histories(
                ["NSE_EQ|ABC", "NSE_EQ|DEF", "BSE_EQ|GHI"]
            )

        self.assertEqual(histories["NSE_EQ|ABC"]["candles"], [{"close": 10}])
        legacy_reads = [
            statement
            for statement, _ in statements
            if "FROM equity_technical_screen_cache" in statement
        ]
        self.assertEqual(len(legacy_reads), 1)
        self.assertIn("cache_key IN (?,?,?)", legacy_reads[0])

    def test_batch_history_checkpoint_read_avoids_candle_payloads(self):
        statements = []

        def execute(statement, arguments=()):
            statements.append((statement, arguments))
            if "FROM daily_equity_history WHERE instrument_key IN" in statement:
                return [
                    {
                        "instrument_key": "NSE_EQ|ABC",
                        "last_synced_date": "2026-12-02",
                        "bar_count": "260",
                    }
                ]
            if "sqlite_master" in statement and "equity_technical_screen_cache" in arguments:
                return [{"name": "equity_technical_screen_cache"}]
            if "FROM equity_technical_screen_cache" in statement:
                return [
                    {
                        "cache_key": "history:NSE_EQ|DEF",
                        "payload_json": (
                            '{"candles":[{"trade_date":"2026-12-01"}],'
                            '"last_synced_date":"2026-12-02"}'
                        ),
                        "fetched_at": 123.0,
                    }
                ]
            return []

        with (
            patch.object(stage_cache, "turso_is_configured", return_value=True),
            patch.object(stage_cache, "_ensure_auxiliary_table"),
            patch.object(stage_cache, "execute_turso_query", side_effect=execute),
        ):
            states = stage_cache.read_daily_equity_history_states(
                ["NSE_EQ|ABC", "NSE_EQ|DEF", "BSE_EQ|GHI"]
            )

        self.assertEqual(
            states["NSE_EQ|ABC"],
            {"last_synced_date": "2026-12-02", "bar_count": 260},
        )
        self.assertEqual(
            states["NSE_EQ|DEF"],
            {"last_synced_date": "2026-12-02", "bar_count": 1},
        )
        checkpoint_queries = [
            statement
            for statement, _ in statements
            if "FROM daily_equity_history WHERE instrument_key IN" in statement
        ]
        self.assertEqual(len(checkpoint_queries), 1)
        self.assertIn("SELECT instrument_key, last_synced_date, bar_count", checkpoint_queries[0])

    def test_existing_generic_stage_schema_is_upgraded_in_place(self):
        statements = []

        def execute(statement, arguments=()):
            statements.append((statement, arguments))
            if statement.startswith("PRAGMA table_info(equity_universe)"):
                return [
                    {"name": "cache_key"},
                    {"name": "payload_json"},
                    {"name": "fetched_at"},
                ]
            return []

        with (
            patch.object(stage_cache, "turso_is_configured", return_value=True),
            patch.object(stage_cache, "execute_turso_query", side_effect=execute),
        ):
            stage_cache._ensure_table("universe")

        statements_text = "\n".join(statement for statement, _ in statements)
        self.assertIn("ALTER TABLE equity_universe ADD COLUMN selection_key TEXT", statements_text)
        self.assertIn(
            "UPDATE equity_universe SET selection_key = cache_key, "
            "universe_snapshot_json = payload_json, updated_at = strftime",
            statements_text,
        )
        self.assertIn(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_equity_universe_selection_key",
            statements_text,
        )

    def test_existing_readable_timestamp_columns_are_removed(self):
        statements = []

        def execute(statement, arguments=()):
            statements.append(statement)
            if statement.startswith("PRAGMA table_info(equity_universe)"):
                return [
                    {"name": "selection_key"},
                    {"name": "universe_snapshot_json"},
                    {"name": "updated_at"},
                    {"name": "updated_at_readable"},
                ]
            return []

        with (
            patch.object(stage_cache, "turso_is_configured", return_value=True),
            patch.object(stage_cache, "execute_turso_query", side_effect=execute),
        ):
            stage_cache._ensure_table("universe")

        self.assertIn(
            "ALTER TABLE equity_universe DROP COLUMN updated_at_readable",
            statements,
        )

    def test_existing_auxiliary_readable_columns_are_removed(self):
        statements = []

        def execute(statement, arguments=()):
            statements.append(statement)
            if statement.startswith("PRAGMA table_info(daily_equity_history)"):
                return [
                    {"name": "instrument_key"},
                    {"name": "candles_json"},
                    {"name": "last_synced_date"},
                    {"name": "bar_count"},
                    {"name": "updated_at"},
                    {"name": "updated_at_readable"},
                ]
            return []

        with patch.object(stage_cache, "execute_turso_query", side_effect=execute):
            stage_cache._ensure_auxiliary_table("history")

        self.assertIn(
            "ALTER TABLE daily_equity_history DROP COLUMN updated_at_readable",
            statements,
        )

    def test_upsert_populates_legacy_required_columns_after_schema_upgrade(self):
        statements = []

        def execute(statement, arguments=()):
            statements.append((statement, arguments))
            if statement.startswith("PRAGMA table_info(equity_universe)"):
                return [
                    {"name": "cache_key"},
                    {"name": "payload_json"},
                    {"name": "fetched_at"},
                ]
            return []

        with (
            patch.object(stage_cache, "turso_is_configured", return_value=True),
            patch.object(stage_cache, "execute_turso_query", side_effect=execute),
        ):
            stage_cache.write_stage_cache(
                "universe", "selection", {"items": [1]}, 123.0
            )

        insert_statement, arguments = next(
            (statement, arguments)
            for statement, arguments in statements
            if statement.startswith("INSERT INTO equity_universe")
        )
        self.assertIn("cache_key, payload_json, fetched_at", insert_statement)
        self.assertIn("ON CONFLICT(selection_key) DO UPDATE SET", insert_statement)
        self.assertEqual(arguments[0], "selection")
        self.assertEqual(arguments[3], "selection")
        self.assertEqual(arguments[4], arguments[1])
        self.assertEqual(arguments[5], "1970-01-01 05:32:03.000+05:30")


if __name__ == "__main__":
    unittest.main()
