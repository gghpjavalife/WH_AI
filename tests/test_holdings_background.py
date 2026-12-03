import threading
import unittest
from concurrent.futures import Future
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

from features.analysis import holdings


_APP = """
import pandas as pd
from features.analysis.holdings import render_stock_holdings_table
render_stock_holdings_table(pd.DataFrame([{
    "Ticker": "ABC", "Qty": 2, "Avg_Price": 100, "LTP": 110,
    "Market_Value": 220, "P&L": 20, "Returns_%": 10, "Allocation_%": 100,
}]), key="holdings_test", theme="dark")
"""


class HoldingsBackgroundTests(unittest.TestCase):
    def test_scanner_match_preserves_broker_position_values_without_fallback(self):
        app = AppTest.from_string("""
import pandas as pd
import streamlit as st
from features.analysis.holdings import render_stock_holdings_table
st.session_state["broker_name"] = "Upstox"
st.session_state["token"] = "session-token"
st.session_state["broker_state"] = "connected"
render_stock_holdings_table(pd.DataFrame([{
    "Ticker": "ABC", "Instrument_Key": "NSE_EQ|INE001", "Qty": 2,
    "Avg_Price": 100, "LTP": 110, "Market_Value": 220, "P&L": 20,
    "Returns_%": 10, "Allocation_%": 25,
}]), key="matched_holdings", theme="dark", layout="home_equity",
scanner_features={"NSE_EQ|INE001": {
    "instrument_key": "NSE_EQ|INE001", "ticker": "ABC", "exchange": "NSE",
    "positive_checks": 15, "horizon_tag": "SHORT + LONG", "row_payload": {},
    "stage3_enrichment": None,
}})
""")
        master = pd.DataFrame([{
            "Symbol": "ABC", "Company": "ABC Limited", "Exchange": "NSE",
        }])
        with patch.object(holdings, "_scanner_feature_research", return_value={
            "signal": "Buy",
            "score": 75,
            "reason": "Cached Jev rules passed.",
            "technical": {"raw_indicators": {}, "bullish_checks": 15,
                          "evaluated_checks": 22, "indicators": []},
            "scanner": {
                "passed": True, "positive_checks": 15, "horizon_tag": "SHORT + LONG",
                "features": {}, "investment_classification": {},
                "reject_reasons": [],
            },
        }), patch("features.equities.scanner._load_indian_equity_master", return_value=master), \
                patch("features.equities.scan_table.show_scan_table") as table, \
                patch.object(holdings, "_HOLDINGS_EXECUTOR") as executor:
            app.run(timeout=5)

        self.assertFalse(app.exception)
        executor.submit.assert_not_called()
        row = table.call_args.args[0][0]
        self.assertEqual(row["quantity"], 2)
        self.assertEqual(row["average"], 100)
        self.assertEqual(row["price"], 110)
        self.assertEqual(row["pnl"], 20)
        self.assertEqual(row["holdingValue"], 220)

    def test_holding_cart_label_uses_listed_company_master(self):
        app = AppTest.from_string("""
import pandas as pd
from features.analysis.holdings import render_stock_holdings_table
render_stock_holdings_table(pd.DataFrame([{
    "Ticker": "SUZLON", "Company": "SUZLON", "Qty": 2, "Avg_Price": 30,
    "LTP": 39, "Market_Value": 78, "P&L": 18, "Returns_%": 30,
    "Allocation_%": 100,
}]), key="holdings_test", theme="dark")
""")
        master = pd.DataFrame([{
            "Symbol": "SUZLON", "Company": "Suzlon Energy Limited", "Exchange": "NSE",
        }])
        with patch("features.equities.scanner._load_indian_equity_master", return_value=master), \
                patch.object(holdings, "_analyze_selected_stock", return_value={
                    "signal": "Hold", "reason": "Test", "errors": {},
                }), \
                patch("features.equities.scan_table.show_scan_table") as table:
            app.run(timeout=5)
        self.assertFalse(app.exception)
        row = table.call_args.args[0][0]
        self.assertEqual(row["ticker"], "SUZLON.NS")
        self.assertEqual(row["label"], "SUZLON · Suzlon Energy Limited (NSE)")

    def test_slow_research_does_not_block_reruns_or_duplicate_work(self):
        started = threading.Event()
        release = threading.Event()

        def research(ticker):
            started.set()
            if not release.wait(5):
                raise RuntimeError("Test research timed out.")
            return {"signal": "Buy", "reason": "Completed", "errors": {}}

        app = AppTest.from_string(_APP)
        with patch.object(holdings, "_analyze_selected_stock", side_effect=research) as fetch, \
                patch("features.equities.scan_table.show_scan_table") as table:
            try:
                app.run(timeout=3)
                self.assertTrue(started.wait(2))
                self.assertFalse(app.exception)
                self.assertEqual(table.call_args.args[0][0]["signal"], "NOT RATED")
                app.run(timeout=3)
                self.assertEqual(fetch.call_count, 1)
                future = next(iter(app.session_state["holding_research_jobs"].values()))
                release.set()
                future.result(timeout=3)
                app.run(timeout=3)
                self.assertFalse(app.exception)
                self.assertEqual(table.call_args.args[0][0]["signal"], "BUY")
                self.assertEqual(app.session_state["holding_research_jobs"], {})
            finally:
                release.set()

    def test_signal_research_is_queued_before_market_context(self):
        app = AppTest.from_string(_APP)
        app.session_state["token"] = "connected"
        app.session_state["broker_state"] = "connected"
        app.session_state["broker_name"] = "Other"
        submissions = []

        def submit(function, *args, **kwargs):
            submissions.append(function)
            future = Future()
            future.set_result(
                {"signal": "Hold", "reason": "Test", "errors": {}}
                if function is holdings._analyze_selected_stock
                else {"error": "Test"}
            )
            return future

        master = pd.DataFrame([{
            "Symbol": "ABC", "Company": "ABC Limited", "Exchange": "NSE",
        }])
        with patch.object(holdings, "_HOLDINGS_EXECUTOR") as executor, \
                patch.object(executor, "submit", side_effect=submit), \
                patch("features.equities.scanner._load_indian_equity_master", return_value=master), \
                patch("features.equities.scan_table.show_scan_table"):
            app.run(timeout=5)

        self.assertFalse(app.exception)
        self.assertIs(submissions[0], holdings._analyze_selected_stock)
        self.assertIs(submissions[1], holdings.load_holding_context)

    def test_cancelled_jobs_are_not_reused(self):
        future = Future()
        state = {"holding_research_jobs": {("research", "ABC"): future}}
        with patch.object(holdings.st, "session_state", state):
            holdings._cancel_holding_jobs()
        self.assertTrue(future.cancelled())
        self.assertNotIn("holding_research_jobs", state)

    def test_running_jobs_are_detached_on_broker_change(self):
        from concurrent.futures import Future

        future = Future()
        future.set_running_or_notify_cancel()
        state = {"holding_research_jobs": {("research", "ABC"): future}}
        with patch.object(holdings.st, "session_state", state):
            holdings._cancel_holding_jobs()
        future.set_result({"signal": "Buy"})
        self.assertNotIn("holding_research_jobs", state)
        self.assertNotIn("stock_research_cache", state)


if __name__ == "__main__":
    unittest.main()
