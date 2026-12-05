import unittest
import time
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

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

    def test_home_recalculates_holdings_with_off_market_spread_autoskip(self):
        from features.home import workspace
        from features.equities import pipeline
        from services.stage2_feature_gatekeeper import GatekeeperConfig

        config = {
            name: False if name.startswith("enable_") else getattr(GatekeeperConfig(), name)
            for name in GatekeeperConfig.__dataclass_fields__
        }
        config["enable_max_spread_pct"] = True
        feature = {
            "instrument_key": "NSE_EQ|ABC",
            "ticker": "ABC",
            "exchange": "NSE",
            "ltp": 100.0,
            "spread_pct": None,
            "horizon_tag": "SHORT + LONG",
            "row_payload": {
                "instrument": {"symbol": "ABC", "segment": "NSE_EQ"},
                "quote": {
                    "last_price": 100.0,
                    "volume": 100_000,
                    "bid_ask_spread_pct": None,
                },
                "features": {"adx_14": 25.0, "choppiness_14": 50.0},
                "fundamentals": {},
                "history_bars": 260,
            },
        }
        state = {
            "_equity_pipeline_state": {
                "equities": {"gatekeeper_config": config, "market_regime": {}}
            }
        }
        features = {"NSE:ABC": feature}

        with (
            patch.object(workspace.st, "session_state", state),
            patch.object(pipeline, "_positive_indicator_count", return_value=15),
        ):
            workspace._apply_current_scanner_decisions(features, "batch-1")

        self.assertTrue(
            feature["current_scanner_decision"]["passed"],
            feature["current_scanner_decision"],
        )
        self.assertIn(
            feature["current_scanner_decision"]["signal_tier"],
            {"STRONG_BUY", "BUY"},
        )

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

    def test_cached_stage2_decision_is_used_without_re_evaluating_rules(self):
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
                "decision": {
                    "passed": True,
                    "signal_tier": "BUY",
                    "score": 74.5,
                    "reject_reasons": [],
                    "investment_classification": {"pass_long": True},
                },
            },
        }
        result = home_holdings_cache.apply_live_jev_gatekeeper(row)
        self.assertTrue(result["passed"])
        self.assertEqual(result["signal_tier"], "BUY")
        self.assertEqual(result["score"], 74.5)
        self.assertEqual(result["investment_classification"], {"pass_long": True})
        self.assertIsNone(row["piotroski_f"])
        self.assertIsNone(row["altman_z"])

    def test_holding_signal_and_panel_use_published_scanner_decision(self):
        research = holdings_ui._scanner_feature_research(
            {
                "positive_checks": 15,
                "horizon_tag": "SHORT + LONG",
                "row_payload": {
                    "features": {"adx_14": 22},
                    "decision": {
                        "passed": True,
                        "signal_tier": "BUY",
                        "score": 74.5,
                        "reject_reasons": [],
                        "investment_classification": {"pass_long": True},
                    },
                },
            }
        )

        self.assertEqual(research["signal"], "Buy")
        self.assertTrue(research["scanner"]["passed"])
        self.assertEqual(research["scanner"]["score"], 74.5)
        self.assertEqual(
            research["scanner"]["investment_classification"]["pass_long"], True
        )

    def test_missing_cached_stage2_decision_is_not_shown_as_rejected(self):
        result = home_holdings_cache.apply_live_jev_gatekeeper(
            {"row_payload": {"decision": {}}}
        )

        self.assertIsNone(result["passed"])
        self.assertIsNone(result["signal_tier"])

    def test_home_signal_uses_current_market_scanner_rules(self):
        from dataclasses import asdict

        from features.equities.pipeline import GatekeeperConfig
        from features.home import workspace

        feature = {
            "instrument_key": "NSE_EQ|ABC",
            "ticker": "ABC",
            "exchange": "NSE",
            "ltp": 10,
            "spread_pct": 0.1,
            "volume": 100_000,
            "turnover_20d": 10_000_000,
            "adx_14": 25,
            "choppiness_14": 50,
            "row_payload": {
                "instrument": {"symbol": "ABC", "segment": "NSE_EQ"},
                "quote": {
                    "last_price": 10,
                    "volume": 100_000,
                    "bid_ask_spread_pct": 0.1,
                },
                "features": {
                    "last_price": 10,
                    "sma_50": 9,
                    "sma_200": 8,
                    "adx_14": 25,
                    "choppiness_14": 50,
                },
                "fundamentals": {},
                "history_bars": 260,
                "decision": {
                    "passed": False,
                    "signal_tier": "REJECTED",
                    "score": 50,
                    "reject_reasons": ["PENNY_PRICE<20.0"],
                },
            },
        }
        config = asdict(GatekeeperConfig())
        config["enable_min_last_price"] = False
        state = {
            "_equity_pipeline_state": {
                "equities": {"gatekeeper_config": config, "market_regime": {}}
            }
        }
        features = {"NSE_EQ|ABC": feature}

        with patch.object(workspace.st, "session_state", state):
            workspace._apply_current_scanner_decisions(features, "batch-1")

        result = home_holdings_cache.apply_live_jev_gatekeeper(feature)
        self.assertFalse(result["passed"])
        self.assertEqual(result["signal_tier"], "REJECTED")
        self.assertNotIn("PENNY_PRICE<20.0", result["reject_reasons"])
        self.assertIn(
            "Positive checks 4/22 below the minimum of 8",
            result["reject_reasons"],
        )
        self.assertEqual(
            feature["row_payload"]["decision"]["signal_tier"], "REJECTED"
        )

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
                    return_value={
                        "NSE:ABC": {
                            "batch_id": "batch-1",
                            "row_payload": {
                                "quote": {"timestamp": "2026-12-03T15:29:00+05:30"}
                            },
                        }
                    },
                ) as load:
            workspace.sync_home_holdings_scanner_cache(
                holdings, pd.DataFrame()
            )
            workspace.sync_home_holdings_scanner_cache(
                holdings, pd.DataFrame()
            )
            workspace.st.caption.assert_not_called()
            self.assertEqual(load.call_count, 1)
            self.assertEqual(state["home_scanner_batch_id"], "batch-1")
            self.assertEqual(
                state["home_scanner_published_at_ist"],
                "2026-12-03 14:15:00.000+05:30",
            )
            self.assertEqual(
                state["home_scanner_market_data_at"],
                datetime(2026, 12, 3, 15, 29, tzinfo=ZoneInfo("Asia/Kolkata")),
            )

            updated_meta = {
                **meta,
                "published_at_ist": "2026-12-03 14:16:00.000+05:30",
            }
            with patch.object(
                workspace, "read_equity_scanner_meta", return_value=updated_meta
            ):
                self.assertEqual(
                    state["home_scanner_published_at_ist"],
                    "2026-12-03 14:15:00.000+05:30",
                )
                state["home_scanner_cache_initialized"] = False
                workspace.sync_home_holdings_scanner_cache(
                    holdings, pd.DataFrame()
                )
            self.assertEqual(load.call_count, 1)
            self.assertEqual(
                state["home_scanner_published_at_ist"],
                "2026-12-03 14:16:00.000+05:30",
            )

            changed_meta = {**meta, "active_batch_id": "batch-2"}
            with patch.object(
                workspace, "read_equity_scanner_meta", return_value=changed_meta
            ):
                state["home_scanner_cache_initialized"] = False
                workspace.sync_home_holdings_scanner_cache(
                    holdings, pd.DataFrame()
                )
            self.assertEqual(load.call_count, 2)

    def test_market_data_timestamp_uses_latest_quote_time_not_batch_time(self):
        from features.home.workspace import (
            _market_data_refresh_label,
            _scanner_quote_updated_at,
        )

        updated_at = _scanner_quote_updated_at(
            {
                "NSE:ABC": {
                    "row_payload": {
                        "quote": {"timestamp": "2026-12-03T15:29:00+05:30"}
                    }
                },
                "BSE:XYZ": {
                    "row_payload": {
                        "quote": {"last_trade_time": 1796292000000}
                    }
                },
                "NSE:BAD": {
                    "row_payload": {"quote": {"timestamp": "not-a-timestamp"}}
                },
            }
        )
        self.assertEqual(
            updated_at,
            datetime.fromtimestamp(1796292000, ZoneInfo("Asia/Kolkata")),
        )
        self.assertEqual(
            _market_data_refresh_label(updated_at),
            "Market data updated · 03 Dec 2026, 15:30 IST",
        )
        self.assertIsNone(_market_data_refresh_label(None))


if __name__ == "__main__":
    unittest.main()
