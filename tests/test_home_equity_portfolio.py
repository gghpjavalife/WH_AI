from __future__ import annotations

from contextlib import nullcontext
from unittest.mock import patch

import pandas as pd
from streamlit.testing.v1 import AppTest

from features.analysis import holdings as holdings_ui
from features.home import workspace as home_workspace
from features.home.equity_portfolio import (
    build_portfolio_ai_payload,
    home_rebalance_add_budget,
    home_rebalance_order_quantity,
    holding_research_metrics,
)
from features.portfolio.positions import build_trading_position_metrics
from ui import header as app_header


def _feature(
    *,
    positive_checks: int = 15,
    horizon: str = "SHORT + LONG",
    passed: bool = True,
    enrichment: dict | None = None,
) -> dict:
    return {
        "instrument_key": "NSE_EQ|ABC",
        "ticker": "ABC",
        "exchange": "NSE",
        "positive_checks": positive_checks,
        "horizon_tag": horizon,
        "change_pct": 1.25,
        "piotroski_f": 8,
        "altman_z": 3.2,
        "promoter_pledge_pct": None,
        "stage3_enrichment": enrichment,
        "current_scanner_decision": {
            "passed": passed,
            "signal_tier": "STRONG_BUY",
        },
        "row_payload": {
            "instrument": {"is_fno": 1, "sector": "Technology"},
            "features": {
                "rvol_20": 1.4,
                "atr_14": 5.0,
                "return_1m_pct": 2.5,
                "return_3m_pct": 7.5,
                "rsi_14": 58.0,
            },
            "fundamentals": {
                "piotroski_f": 8,
                "altman_z": 3.2,
                "promoter_pledge_pct": None,
                "roe": 18.0,
                "roce": 22.0,
            },
            "decision": {"passed": passed, "signal_tier": "STRONG_BUY"},
        },
    }


def _holding() -> dict:
    return {
        "Ticker": "ABC",
        "Company": "ABC Limited",
        "Exchange": "NSE",
        "Qty": 2,
        "Avg_Price": 100.0,
        "LTP": 125.0,
        "Market_Value": 248.0,
        "P&L": 47.25,
        "Returns_%": 23.625,
        "Instrument_Key": "NSE_EQ|ABC",
    }


def test_home_metrics_use_scanner_research_without_overwriting_broker_position_values():
    metrics = holding_research_metrics(_holding(), _feature(), 1000.0)

    assert metrics["weight_pct"] == 24.8
    assert metrics["action"] == "ADD / STRONG BUY"
    assert metrics["horizon"] == "3–12M • 3Y+"
    assert metrics["positive_checks"] == 15
    assert metrics["gate_why"] == "All Gates Passed"
    assert metrics["ltp"] == 125.0
    assert metrics["avg_cost"] == 100.0
    assert metrics["market_value"] == 248.0
    assert metrics["pnl"] == 47.25
    assert metrics["return_pct"] == 23.625
    assert metrics["daily_change_pct"] == 1.25
    assert metrics["return_1m_pct"] == 2.5
    assert metrics["return_3m_pct"] == 7.5
    assert metrics["atr_trailing_stop"] == 115.0
    assert metrics["is_fno"] is True
    assert len(metrics["indicator_checks"]) == 22


def test_home_returns_prefer_nonzero_cached_returns_over_placeholder_zeroes():
    feature = _feature()
    feature.pop("return_1m_pct", None)
    feature.pop("return_3m_pct", None)
    feature.pop("return_1d_pct", None)
    feature["row_payload"]["features"].pop("return_1m_pct")
    feature["row_payload"]["features"].pop("return_3m_pct")
    feature["row_payload"]["features"].pop("return_1d_pct", None)
    feature["row_payload"].update(
        return_1d_pct=1.75,
        return_1m_pct=4.5,
        return_3m_pct=-2.25,
    )
    feature["change_pct"] = 0.0
    holding = _holding()
    holding["Daily_Change_%"] = 0.0

    metrics = holding_research_metrics(holding, feature, 1000.0)

    assert metrics["daily_change_pct"] == 1.75
    assert metrics["return_1m_pct"] == 4.5
    assert metrics["return_3m_pct"] == -2.25


def test_home_returns_read_alternate_cached_scanner_field_shapes():
    feature = _feature()
    feature["change_pct"] = 0.0
    feature["row_payload"] = {
        "features": {},
        "scanner_fields": {
            "return_1d_pct": 1.1,
            "Return_1m_%": 3.2,
            "return_3m_pct": -1.4,
        },
        "technicals": {"Return_1m_%": 4.8},
    }

    metrics = holding_research_metrics(_holding(), feature, 1000.0)

    assert metrics["daily_change_pct"] == 1.1
    assert metrics["return_1m_pct"] == 3.2
    assert metrics["return_3m_pct"] == -1.4


def test_feature_badges_include_ai_insights_control(monkeypatch):
    badges = []
    monkeypatch.setattr(app_header.st, "container", lambda **kwargs: nullcontext())
    monkeypatch.setattr(app_header.st, "popover", lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(
        app_header.st,
        "badge",
        lambda label, **kwargs: badges.append(label),
    )
    monkeypatch.setattr(app_header.st, "markdown", lambda *args, **kwargs: None)
    monkeypatch.setattr(app_header.st, "caption", lambda *args, **kwargs: None)

    app_header.render_feature_badges()

    assert "AI insights" in badges
    assert "JEV guardrails" in badges


def test_home_actions_respect_watch_and_reject_gates():
    watch = holding_research_metrics(
        _holding(), _feature(positive_checks=9), 1000.0
    )
    rejected = holding_research_metrics(
        _holding(), _feature(positive_checks=14, horizon="REJECT"), 1000.0
    )
    assert watch["action"] == "WATCH"
    assert watch["gate_why"] == "Tech 9/22 • Watch"
    assert rejected["action"] == "TRIM / EXIT"
    assert rejected["gate_why"] == "Horizon REJECT"


def test_home_rebalance_sizing_preserves_cash_cap_and_whole_share_rules():
    assert home_rebalance_add_budget(10_000.0, 2_000.0, 2) == 250.0
    assert home_rebalance_add_budget(10_000.0, 40.0, 2) == 20.0
    assert home_rebalance_add_budget(10_000.0, 100.0, 0) == 0.0

    assert home_rebalance_order_quantity("ADD", 10, 100.0, 250.0) == 2
    assert home_rebalance_order_quantity("ADD", 10, 0.0, 250.0) == 0
    assert home_rebalance_order_quantity("TRIM", 10, 100.0, 250.0) == -2
    assert home_rebalance_order_quantity("TRIM", 2, 100.0, 250.0) == -1
    assert home_rebalance_order_quantity("TRIM", 0, 100.0, 250.0) == 0


def test_home_trading_table_calculations_preserve_signed_pnl_and_gross_allocation():
    app = AppTest.from_string(
        """
import pandas as pd
import streamlit as st
from unittest.mock import patch
from features.home import workspace

equity_holdings = pd.DataFrame()
trading_positions = pd.DataFrame([
    {"Ticker": "ABC", "Instrument_Key": "NSE_EQ|ABC", "Qty": 2,
     "Avg_Price": 100.0, "LTP": 110.0},
    {"Ticker": "XYZ", "Instrument_Key": "NSE_EQ|XYZ", "Qty": -3,
     "Avg_Price": 60.0, "LTP": 50.0},
])
with patch.object(workspace, "_render_home_equity_pipeline_bar"), \\
     patch.object(workspace, "render_stock_holdings_table",
                  side_effect=lambda frame, **kwargs:
                  st.session_state.__setitem__(
                      "captured_trading_rows", frame.to_dict("records")
                  )):
    workspace._render_home_holdings_content(
        equity_holdings, trading_positions, pd.DataFrame()
    )
"""
    )
    app.run()

    assert not app.exception
    rows = app.session_state["captured_trading_rows"]
    assert rows[0]["Gross_Exposure"] == 220.0
    assert rows[0]["P&L"] == 20.0
    assert rows[0]["Returns_%"] == 10.0
    assert rows[0]["Allocation_%"] == 220 / 370 * 100
    assert rows[1]["Gross_Exposure"] == 150.0
    assert rows[1]["P&L"] == 30.0
    assert rows[1]["Returns_%"] == 30 / 180 * 100
    assert rows[1]["Allocation_%"] == 150 / 370 * 100


def test_trading_position_metrics_keep_zero_investment_and_zero_total_behavior():
    positions = pd.DataFrame(
        [{"Qty": 1, "Avg_Price": 0.0, "LTP": 12.0}]
    )
    result = build_trading_position_metrics(positions, 0.0)

    assert result.loc[0, "Gross_Exposure"] == 12.0
    assert result.loc[0, "P&L"] == 12.0
    assert result.loc[0, "Returns_%"] == 0.0
    assert result.loc[0, "Allocation_%"] == 0.0
    assert "Gross_Exposure" not in positions.columns


def test_portfolio_ai_payload_contains_only_broker_session_values_and_cached_research():
    payload = build_portfolio_ai_payload(
        [_holding()],
        {"NSE:ABC": _feature(enrichment=None)},
        broker="Zerodha",
        available_cash=321.5,
        active_batch_id="batch-7",
        total_portfolio_value=1000.0,
    )

    assert payload["available_cash"] == 321.5
    assert payload["active_batch_id"] == "batch-7"
    assert payload["holdings"][0]["broker_position"] == {
        "weight_pct": 24.8,
        "qty": 2.0,
        "avg_cost": 100.0,
        "ltp": 125.0,
        "market_value": 248.0,
        "pnl": 47.25,
        "return_pct": 23.625,
    }
    assert payload["holdings"][0]["research"]["tech_score"] == 15
    assert payload["holdings"][0]["research"]["atr_14"] == 5.0
    assert payload["data_gap_warnings"] == [
        "ABC: Stage 3 options/news are not enriched in DB yet."
    ]
    assert payload["portfolio_metrics"]["top3_concentration_pct"] == 24.8


def test_home_holdings_render_db_only_table_without_external_stock_jobs():
    display = pd.DataFrame([_holding()])
    display["Investment"] = 200.0
    display["Allocation_%"] = 24.8
    state = {
        "token": "session-token",
        "broker_state": {},
        "broker_name": "Zerodha",
        "balance": 500.0,
        "home_total_portfolio_value": 1000.0,
        "home_scanner_features": {"NSE:ABC": _feature()},
        "home_portfolio_ai_current_hash": None,
    }
    with (
        patch.object(holdings_ui.st, "session_state", state),
        patch("features.equities.scan_table.show_scan_table") as table,
        patch.object(holdings_ui, "_analyze_selected_stock") as research,
        patch.object(holdings_ui, "load_holding_context") as context,
        patch("features.analysis.fundamentals.requests.get") as yahoo,
    ):
        holdings_ui.render_stock_holdings_table(
            display,
            key="home-db-only",
            theme="dark",
            layout="home_equity",
            scanner_features=state["home_scanner_features"],
        )

    research.assert_not_called()
    context.assert_not_called()
    yahoo.assert_not_called()
    columns = table.call_args.args[1]["columns"]
    assert [column[1] for column in columns] == [
        "TICKER",
        "ACTION",
        "WEIGHT %",
        "P&L",
        "RETURN %",
        "1D %",
        "1M %",
        "3M %",
        "LTP",
        "AVG COST",
        "MKT VALUE",
        "HORIZON",
        "TECH SCORE",
        "GATE WHY",
        "AI REVIEW",
    ]
    assert table.call_args.args[0][0]["price"] == 125.0
    assert table.call_args.args[0][0]["average"] == 100.0
    assert table.call_args.args[0][0]["holdingValue"] == 248.0
    assert table.call_args.args[0][0]["pnl"] == 47.25
    assert table.call_args.args[0][0]["chg"] == 1.25
    assert table.call_args.args[0][0]["m1"] == 2.5
    assert table.call_args.args[0][0]["m3"] == 7.5
    row = table.call_args.args[0][0]
    assert [tab["title"] for tab in row["homeTabs"]] == [
        "Position & Risk",
        "Technicals & Gate",
        "Fundamentals",
        "Options & News",
    ]
    assert len(row["homeTabs"][1]["items"]) == 24
    assert row["ind"]["home_pledge"][0] == "—"
    assert row["ai_review"] == "—"
    assert state["balance"] == 500.0


def test_portfolio_ai_button_uses_one_cached_gemini_call_and_no_stock_http():
    app = AppTest.from_string(
        """
import pandas as pd
import streamlit as st
from features.home.workspace import _render_home_equity_pipeline_bar

st.session_state["balance"] = 500.0
st.session_state["broker_name"] = "Zerodha"
st.session_state["portfolio"] = pd.DataFrame()
st.session_state["equity_holdings"] = pd.DataFrame([{
    "Ticker": "ABC", "Company": "ABC Ltd", "Exchange": "NSE",
    "Qty": 2, "Avg_Price": 100.0, "LTP": 125.0, "Market_Value": 248.0,
    "P&L": 47.25, "Returns_%": 23.625, "Instrument_Key": "NSE_EQ|ABC",
}])
st.session_state["home_scanner_features"] = {"NSE:ABC": {
    "instrument_key": "NSE_EQ|ABC", "ticker": "ABC", "exchange": "NSE",
    "positive_checks": 15, "horizon_tag": "SHORT + LONG", "piotroski_f": 8,
    "change_pct": 1.25, "stage3_enrichment": None,
    "current_scanner_decision": {"passed": True, "signal_tier": "STRONG_BUY"},
    "row_payload": {
        "instrument": {"sector": "Technology"},
        "features": {"rvol_20": 1.4, "atr_14": 5.0, "return_1m_pct": 2.5},
        "fundamentals": {"piotroski_f": 8, "roe": 18.0},
        "decision": {"passed": True, "signal_tier": "STRONG_BUY"},
    },
}}
st.session_state["home_fno_positions"] = [{"symbol": "NIFTY", "market_value": 50.0}]
_render_home_equity_pipeline_bar(
    st.session_state["equity_holdings"],
    st.session_state["home_scanner_features"],
    1000.0,
    "batch-7",
    trading_positions=pd.DataFrame([{"symbol": "XYZ", "market_value": 75.0}]),
    mutual_funds=pd.DataFrame([{"Name": "Fund A", "Latest_NAV": 10.0, "Units": 10}]),
    fno_positions=st.session_state["home_fno_positions"],
)
"""
    )
    thesis = {
        "portfolio_health_summary": "Portfolio is balanced.",
        "top3_concentration_pct": 24.8,
        "sector_exposure": [{"sector": "Technology", "weight_pct": 24.8}],
        "cash_deployment_guidance": "Keep cash available.",
        "action_plan": [
            {
                "symbol": "ABC",
                "action": "HOLD",
                "confidence_pct": 80,
                "target_price": 140,
                "trailing_stop": 115,
                "rationale": "Cached technical and fundamental data are constructive.",
            }
        ],
    }
    with (
        patch.object(home_workspace, "_home_gemini_api_key", return_value="gemini-key"),
        patch(
            "services.stage4_ai_thesis.call_gemini_portfolio_thesis",
            return_value=thesis,
        ) as gemini,
        patch("requests.get", side_effect=AssertionError("unexpected external HTTP")),
    ):
        app.run()
        app.button(key="home_portfolio_ai_thesis_button").set_value(True).run()
        app.button(key="home_portfolio_ai_thesis_button").set_value(True).run()

    assert not app.exception
    assert gemini.call_count == 1
    payload = gemini.call_args.args[0]
    assert payload["trading_positions"][0]["symbol"] == "XYZ"
    assert payload["mutual_fund_holdings"][0]["name"] == "Fund A"
    assert payload["fno_positions"][0]["symbol"] == "NIFTY"
    assert payload["available_cash"] == 500.0
    assert app.session_state["balance"] == 500.0
    assert len(app.session_state["home_portfolio_ai_theses"]) == 1
