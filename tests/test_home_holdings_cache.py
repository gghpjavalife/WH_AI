import unittest
import time
from unittest.mock import patch

import pandas as pd

from features.analysis import holdings as holdings_ui
from services import home_holdings_cache


def _feature_row(instrument_key="NSE_EQ|INE001", ticker="ABC", isin="INE001"):
    return {
        "instrument_key": instrument_key,
        "ticker": ticker,
        "exchange": "NSE",
        "row_payload": {"instrument": {"isin": isin}},
    }


class HomeHoldingsCacheTests(unittest.TestCase):
    def _load_with_rows(self, holding, rows, broker):
        with patch.object(home_holdings_cache, "turso_is_configured", return_value=True), \
                patch.object(home_holdings_cache, "_query_feature_rows", return_value=rows), \
                patch.object(home_holdings_cache, "_load_enrichment", return_value={}):
            return home_holdings_cache.load_scanner_features_for_holdings(
                [holding], active_batch_id="batch-1", broker=broker
            )

    def test_upstox_matches_only_exact_equity_instrument_key(self):
        holding = {
            "Instrument_Key": "NSE_EQ|INE001",
            "Ticker": "ABC",
            "Exchange": "NSE",
        }
        rows = [_feature_row()]
        result = self._load_with_rows(holding, rows, "Upstox")
        self.assertIn("NSE_EQ|INE001", result)

        derivative = {
            **holding,
            "Instrument_Key": "NSE_FO|INE001",
        }
        self.assertEqual(self._load_with_rows(derivative, rows, "Upstox"), {})

    def test_other_brokers_prefer_isin_then_fall_back_to_exchange_ticker(self):
        holding = {
            "ISIN": "INE001",
            "Ticker": "ABC",
            "Exchange": "NSE",
        }
        rows = [_feature_row()]
        result = self._load_with_rows(holding, rows, "Zerodha")
        self.assertIn("ISIN:INE001:NSE", result)

        ticker_only = {"Ticker": "ABC-EQ", "Exchange": "NSE"}
        self.assertIn(
            "NSE:ABC",
            self._load_with_rows({"Ticker": "ABC-EQ"}, rows, "Angel One"),
        )
        self.assertIn(
            "NSE:ABC",
            self._load_with_rows(ticker_only, rows, "Dhan"),
        )

    def test_unmatched_and_unconfigured_holdings_are_left_for_fallback(self):
        holding = {"Ticker": "MISSING", "Exchange": "NSE"}
        with patch.object(home_holdings_cache, "turso_is_configured", return_value=True), \
                patch.object(home_holdings_cache, "_query_feature_rows", return_value=[]):
            self.assertEqual(
                home_holdings_cache.load_scanner_features_for_holdings(
                    [holding], active_batch_id="batch-1", broker="Zerodha"
                ),
                {},
            )
        with patch.object(home_holdings_cache, "turso_is_configured", return_value=False):
            self.assertEqual(
                home_holdings_cache.load_scanner_features_for_holdings(
                    [holding], broker="Zerodha"
                ),
                {},
            )

    def test_matched_enrichment_older_than_seven_days_remains_available(self):
        row = _feature_row()
        token = "analytics-token"
        cache_key = home_holdings_cache._cache_key(
            row["instrument_key"], row["ticker"], row["exchange"], token
        )
        fetched_at = time.time() - 8 * 24 * 60 * 60
        with (
            patch.object(home_holdings_cache, "turso_is_configured", return_value=True),
            patch.object(
                home_holdings_cache,
                "configured_value",
                return_value=token,
            ),
            patch.object(
                home_holdings_cache,
                "execute_turso_query",
                return_value=[
                    {
                        "enrichment_key": cache_key,
                        "enrichment_json": '{"news_and_consensus":{"status":"PERSISTED"}}',
                        "fetched_at": fetched_at,
                    }
                ],
            ),
        ):
            result = home_holdings_cache._load_enrichment([row])

        enrichment = result["NSE_EQ|INE001"]
        self.assertEqual(enrichment["fetched_at"], fetched_at)
        self.assertEqual(
            enrichment["news_and_consensus"]["status"], "PERSISTED"
        )

    def test_matched_holding_details_show_persisted_feature_and_enrichment_times(self):
        fetched_at = time.time() - 8 * 24 * 60 * 60
        feature = {
            **_feature_row(),
            "updated_at": "2026-12-03 14:15:00.123+05:30",
            "stage3_enrichment": {
                "fetched_at": fetched_at,
                "news_and_consensus": {"status": "PERSISTED"},
            },
        }
        row = {}
        research = {
            "scanner": {
                "passed": True,
                "horizon_tag": "LONG-TERM",
                "positive_checks": 12,
                "features": {},
                "investment_classification": {},
            }
        }

        holdings_ui._append_scanner_feature_details(
            row, feature, research, "2026-12-03 14:15:00.123+05:30"
        )

        rendered = [value[0] for value in row["ind"].values()]
        self.assertIn("2026-12-03 14:15:00.123+05:30", rendered)
        self.assertTrue(any(value.endswith("+05:30") for value in rendered))

    def test_missing_fundamentals_remain_unknown_during_live_jev_evaluation(self):
        row = {
            "instrument_key": "NSE_EQ|INE001",
            "ltp": 100,
            "spread_pct": 0.1,
            "volume": 100_000,
            "adx_14": 22,
            "choppiness_14": 50,
            "piotroski_f": None,
            "altman_z": None,
            "promoter_pledge_pct": None,
            "history_bars": 100,
            "is_locked": 0,
            "positive_checks": 15,
            "horizon_tag": "SHORT + LONG",
            "row_payload": {
                "quote": {},
                "features": {"adx_14": 22, "choppiness_14": 50},
                "history_bars": 100,
                "decision": {"investment_classification": {}},
            },
        }
        result = home_holdings_cache.apply_live_jev_gatekeeper(row)
        self.assertTrue(result["passed"])
        self.assertIsNone(row["piotroski_f"])
        self.assertIsNone(row["altman_z"])

    def test_home_signals_reload_only_when_batch_or_holdings_change(self):
        from features.home import workspace

        state = {"broker_name": "Zerodha"}
        holdings = pd.DataFrame([{"Ticker": "ABC"}])
        meta = {
            "active_batch_id": "batch-1",
            "published_at_ist": "2026-12-03 14:15:00.000+05:30",
        }
        with patch.object(workspace.st, "session_state", state), \
                patch.object(workspace.st, "caption"), \
                patch.object(workspace, "turso_is_configured", return_value=True), \
                patch.object(workspace, "read_equity_scanner_meta", return_value=meta), \
                patch.object(
                    workspace,
                    "load_scanner_features_for_holdings",
                    return_value={"NSE:ABC": {"batch_id": "batch-1"}},
                ) as load:
            workspace.sync_home_holdings_scanner_cache(
                holdings, pd.DataFrame()
            )
            workspace.sync_home_holdings_scanner_cache(
                holdings, pd.DataFrame()
            )
            self.assertEqual(load.call_count, 1)
            self.assertEqual(state["home_scanner_batch_id"], "batch-1")
            self.assertEqual(
                state["home_scanner_published_at_ist"],
                "2026-12-03 14:15:00.000+05:30",
            )

            changed_meta = {**meta, "active_batch_id": "batch-2"}
            with patch.object(
                workspace, "read_equity_scanner_meta", return_value=changed_meta
            ):
                workspace.sync_home_holdings_scanner_cache(
                    holdings, pd.DataFrame()
                )
            self.assertEqual(load.call_count, 2)


if __name__ == "__main__":
    unittest.main()
