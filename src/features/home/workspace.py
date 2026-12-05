"""Portfolio home summary and interactive allocation visualization."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, time as datetime_time
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from ..analysis.panel import render_analysis_brief
from ..analysis.holdings import render_stock_holdings_table
from ..analysis.stock_context import holding_identity
from ..equities.workspace import build_equity_holdings_display
from ..portfolio.metrics import calculate_allocation
from ..shared.performance import style_returns
from services.cloud import turso_is_configured
from services.home_holdings_cache import (
    holding_cache_key,
    load_scanner_features_for_holdings,
)
from services.stage_cache import read_equity_scanner_meta
from core.logging import log_failure
from ui.helpers import workspace_subtabs_css

ALLOCATION_DESCRIPTIONS = {
    "Equity": "Broker-reported long-term equity holdings",
    "Trading": "Open broker-reported trading positions (gross exposure)",
    "Mutual funds": "Units valued at each fund's latest reported NAV",
    "Options": "Not separately classified by the current broker adapter",
    "Futures": "Not separately classified by the current broker adapter",
}
ALLOCATION_COLORS = {
    "dark": {
        "Equity": "#2563EB",
        "Trading": "#7C3AED",
        "Mutual funds": "#B45309",
        "Options": "#BE185D",
        "Futures": "#475569",
    },
    "light": {
        "Equity": "#1D4ED8",
        "Trading": "#6D28D9",
        "Mutual funds": "#B45309",
        "Options": "#BE185D",
        "Futures": "#475569",
    },
}
_IST = ZoneInfo("Asia/Kolkata")


def _scanner_quote_updated_at(
    scanner_features: dict[str, dict[str, Any]],
) -> datetime | None:
    timestamps = []
    for feature in scanner_features.values():
        if not isinstance(feature, dict):
            continue
        payload = feature.get("row_payload")
        quote = payload.get("quote") if isinstance(payload, dict) else None
        if not isinstance(quote, dict):
            continue
        value = quote.get("timestamp") or quote.get("last_trade_time")
        if value is None or isinstance(value, bool):
            continue
        try:
            if isinstance(value, (int, float)) or (
                isinstance(value, str) and value.strip().isdigit()
            ):
                epoch = float(value)
                if epoch > 1e12:
                    epoch /= 1000
                updated_at = datetime.fromtimestamp(epoch, _IST)
            elif isinstance(value, str):
                updated_at = datetime.fromisoformat(
                    value.strip().replace("Z", "+00:00")
                )
                if updated_at.tzinfo is None:
                    updated_at = updated_at.replace(tzinfo=_IST)
                updated_at = updated_at.astimezone(_IST)
            else:
                continue
        except (OverflowError, OSError, TypeError, ValueError):
            continue
        timestamps.append(updated_at)
    return max(timestamps) if timestamps else None


def _market_data_refresh_label(value: datetime | None) -> str | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=_IST)
    return value.astimezone(_IST).strftime(
        "Market data updated · %d %b %Y, %H:%M IST"
    )


def _apply_current_scanner_decisions(
    scanner_features: dict[str, dict[str, Any]],
    batch_id: str | None,
) -> None:
    if not scanner_features:
        return

    from features.equities.pipeline import (
        GatekeeperConfig,
        _nifty_market_regime,
        _scanner_snapshot_table_rows,
    )
    from services.stage0_bootstrap import read_stage0_cache

    pipeline_states = st.session_state.get("_equity_pipeline_state")
    pipeline_state = (
        pipeline_states.get("equities")
        if isinstance(pipeline_states, dict)
        else None
    )
    pipeline_state = pipeline_state if isinstance(pipeline_state, dict) else {}
    config_values = pipeline_state.get("gatekeeper_config")
    config = GatekeeperConfig(
        **(config_values if isinstance(config_values, dict) else {})
    )
    market_regime = pipeline_state.get("market_regime")
    if not isinstance(market_regime, dict):
        try:
            market_regime = _nifty_market_regime(read_stage0_cache())
        except (OSError, RuntimeError, sqlite3.Error, TimeoutError) as error:
            log_failure("Home holdings Stage 0 regime read", error)
            market_regime = _nifty_market_regime(None)

    snapshot_rows = []
    instruments = []
    for feature in scanner_features.values():
        if not isinstance(feature, dict):
            continue
        instrument_key = str(feature.get("instrument_key") or "").strip().upper()
        if not instrument_key:
            continue
        payload = feature.get("row_payload")
        payload = dict(payload) if isinstance(payload, dict) else {}
        scanner_fields = {
            field: feature.get(field)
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
                "is_locked",
            )
        }
        scanner_fields["history_bars"] = payload.get("history_bars")
        payload["scanner_fields"] = scanner_fields
        exchange = str(feature.get("exchange") or "").strip().upper()
        instruments.append(
            {
                "instrument_key": instrument_key,
                "symbol": str(feature.get("ticker") or "").strip().upper(),
                "segment": "BSE_EQ" if exchange == "BSE" else "NSE_EQ",
            }
        )
        snapshot_rows.append(
            {
                "instrument_key": instrument_key,
                "symbol": feature.get("ticker"),
                "payload": payload,
            }
        )

    _, decisions, _, _, _ = _scanner_snapshot_table_rows(
        {"batch_id": batch_id, "rows": snapshot_rows},
        instruments,
        config,
        market_regime,
    )
    for feature in scanner_features.values():
        if not isinstance(feature, dict):
            continue
        instrument_key = str(feature.get("instrument_key") or "").strip().upper()
        decision = decisions.get(instrument_key)
        if decision is None:
            feature.pop("current_scanner_decision", None)
        else:
            feature["current_scanner_decision"] = asdict(decision)


def build_allocation_chart(
    metrics: dict[str, Any], theme_type: str = "dark"
) -> go.Figure:
    """Build a single hoverable, normalized stacked bar for the portfolio mix."""
    palette = ALLOCATION_COLORS.get(theme_type, ALLOCATION_COLORS["dark"])
    font_color = "#1F2937" if theme_type == "light" else "#E2E8F0"
    total = metrics["total_investments"]
    chart = go.Figure()
    for asset_name, value in metrics["allocation"].items():
        if value <= 0:
            continue
        share = value / total * 100 if total else 0.0
        chart.add_trace(
            go.Bar(
                name=asset_name,
                x=[share],
                y=["Portfolio"],
                orientation="h",
                marker={
                    "color": palette[asset_name],
                    "line": {
                        "color": (
                            "rgba(255,255,255,0.24)"
                            if theme_type == "dark"
                            else "rgba(15,23,42,0.18)"
                        ),
                        "width": 1,
                    },
                },
                customdata=[
                    [
                        value,
                        share,
                        metrics["asset_counts"][asset_name],
                        metrics["pnl_by_asset"][asset_name],
                        ALLOCATION_DESCRIPTIONS[asset_name],
                    ]
                ],
                text=[f"{asset_name} · {share:.1f}%" if share >= 12 else ""],
                textposition="inside",
                insidetextanchor="middle",
                textfont={
                    "family": "Inter, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif",
                    "size": 13,
                    "color": "#FFFFFF",
                },
                hovertemplate=(
                    "<b>%{fullData.name}</b><br>"
                    "Value: ₹%{customdata[0]:,.2f}<br>"
                    "Portfolio share: %{customdata[1]:.1f}%<br>"
                    "Positions/funds: %{customdata[2]}<br>"
                    "P&L: ₹%{customdata[3]:,.2f}<br>"
                    "%{customdata[4]}<extra></extra>"
                ),
            )
        )
    chart.update_layout(
        font={
            "family": "Inter, -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif",
            "size": 13,
            "color": font_color,
        },
        barmode="stack",
        barnorm="percent",
        transition={"duration": 650, "easing": "cubic-in-out"},
        height=135,
        margin={"l": 8, "r": 8, "t": 0, "b": 0},
        showlegend=True,
        legend={
            "orientation": "h",
            "y": -0.16,
            "x": 0,
            "xanchor": "left",
            "font": {"size": 12, "color": font_color},
            "itemsizing": "constant",
            "traceorder": "normal",
        },
        xaxis={
            "visible": False,
            "range": [0, 100],
            "fixedrange": True,
        },
        yaxis={"visible": False, "fixedrange": True},
        uniformtext={"minsize": 11, "mode": "hide"},
        bargap=0.55,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )
    return chart


def render_home_dashboard(
    balance: float,
    equity_holdings: pd.DataFrame,
    trading_positions: pd.DataFrame,
    mutual_funds: pd.DataFrame,
) -> dict[str, Any]:
    metrics = calculate_allocation(
        balance,
        equity_holdings,
        trading_positions,
        mutual_funds,
    )
    with st.container(horizontal=True):
        st.metric(
            "Invested",
            f"₹{metrics['invested_amount']:,.2f}",
            border=True,
            icon=":material/savings:",
            help="Total cost basis across supported asset classes.",
        )
        st.metric(
            "Total portfolio",
            f"₹{metrics['total_portfolio_value']:,.2f}",
            border=True,
            icon=":material/account_balance_wallet:",
            help="Current asset value plus available broker cash.",
        )
        st.metric(
            "Available cash",
            f"₹{metrics['cash']:,.2f}",
            border=True,
            icon=":material/payments:",
        )
        st.metric(
            "Combined P&L",
            f"₹{metrics['total_pnl']:,.2f}",
            border=True,
            icon=":material/trending_up:",
        )

    return metrics


def _render_home_summary_content(
    balance: float,
    equity_holdings: pd.DataFrame,
    trading_positions: pd.DataFrame,
    mutual_funds: pd.DataFrame,
) -> None:
    render_home_dashboard(
        st.session_state.get("balance", balance),
        st.session_state.get("equity_holdings", equity_holdings),
        st.session_state.get("portfolio", trading_positions),
        st.session_state.get("mutual_funds", mutual_funds),
    )


def _render_home_holdings_content(
    equity_holdings: pd.DataFrame,
    trading_positions: pd.DataFrame,
    mutual_funds: pd.DataFrame,
) -> None:
    equity_holdings = st.session_state.get("equity_holdings", equity_holdings)
    trading_positions = st.session_state.get("portfolio", trading_positions)
    mutual_funds = st.session_state.get("mutual_funds", mutual_funds)
    metrics = calculate_allocation(
        st.session_state.get("balance", 0.0),
        equity_holdings,
        trading_positions,
        mutual_funds,
    )
    if (
        st.session_state.get("token")
        and st.session_state.get("broker_state")
    ):
        sync_home_holdings_scanner_cache(equity_holdings, trading_positions)
    scanner_features = st.session_state.get("home_scanner_features", {})
    scanner_features = scanner_features if isinstance(scanner_features, dict) else {}
    scanner_market_data_at = st.session_state.get("home_scanner_market_data_at")
    scanner_published_at_ist = st.session_state.get(
        "home_scanner_published_at_ist"
    )
    total_investments = metrics["total_investments"]
    allocations = metrics["allocation"]
    fno_value = allocations["Options"] + allocations["Futures"]

    def share(value: float) -> float:
        return (
            value / total_investments * 100
            if total_investments > 0
            else 0.0
        )

    tab_labels = [
        f"Equities · {share(allocations['Equity']):.1f}%",
        f"Trading · {share(allocations['Trading']):.1f}%",
        f"Mutual Funds · {share(allocations['Mutual funds']):.1f}%",
        f"F&O · {share(fno_value):.1f}%",
    ]
    theme = getattr(st.context.theme, "type", "light")

    with st.container(key="home_holdings_tabs"):
        st.html(workspace_subtabs_css("home_holdings_tabs"))
        equity_tab, trading_tab, funds_tab, fno_tab = st.tabs(tab_labels)

        with equity_tab:
            if equity_holdings.empty:
                st.info("No equity holdings were returned by the connected broker.")
            else:
                equity_display = build_equity_holdings_display(
                    equity_holdings, total_investments
                )
                refresh_label = _market_data_refresh_label(
                    scanner_market_data_at
                )
                if refresh_label:
                    st.caption(refresh_label)
                render_stock_holdings_table(
                    equity_display,
                    key="home_equity_holdings_table",
                    theme=theme,
                    layout="home_equity",
                    scanner_features=scanner_features,
                    scanner_published_at_ist=scanner_published_at_ist,
                )

        with trading_tab:
            if trading_positions.empty:
                st.info("The broker returned no open trading positions.")
            else:
                trading_display = trading_positions.copy()
                trading_display["Gross_Exposure"] = (
                    trading_display["Qty"].abs() * trading_display["LTP"]
                )
                trading_display["P&L"] = trading_display["Qty"] * (
                    trading_display["LTP"] - trading_display["Avg_Price"]
                )
                investment = (
                    trading_display["Qty"].abs() * trading_display["Avg_Price"]
                )
                trading_display["Returns_%"] = (
                    trading_display["P&L"]
                    .div(investment.where(investment.ne(0)))
                    .fillna(0.0)
                    * 100
                )
                trading_display["Allocation_%"] = (
                    trading_display["Gross_Exposure"]
                    .div(total_investments)
                    .fillna(0.0)
                    * 100
                    if total_investments > 0
                    else 0.0
                )
                broker = str(st.session_state.get("broker_name") or "")
                stock_mask = pd.Series(
                    [holding_identity(row, "trading", broker) is not None
                     for _, row in trading_display.iterrows()],
                    index=trading_display.index,
                )
                if stock_mask.any():
                    render_stock_holdings_table(
                        trading_display.loc[stock_mask],
                        key="home_trading_positions_table",
                        theme=theme,
                        layout="trading",
                        scanner_features=scanner_features,
                        scanner_published_at_ist=scanner_published_at_ist,
                    )
                if (~stock_mask).any():
                    st.caption("Other positions are shown without stock-specific research.")
                    st.dataframe(style_returns(trading_display.loc[~stock_mask], theme=theme), hide_index=True)

        with funds_tab:
            if mutual_funds.empty:
                st.info(
                    "No mutual-fund holdings were returned by the connected broker. "
                    "Check the Mutual Funds tab to import a statement."
                )
            else:
                fund_display = mutual_funds.copy()
                fund_display["Invested_Value"] = (
                    fund_display["Units"] * fund_display["Avg_NAV"]
                )
                fund_display["Current_Value"] = (
                    fund_display["Units"] * fund_display["Latest_NAV"]
                )
                fund_display["P&L"] = (
                    fund_display["Current_Value"] - fund_display["Invested_Value"]
                )
                fund_display["Returns_%"] = fund_display.apply(
                    lambda row: row["P&L"] / row["Invested_Value"] * 100
                    if row["Invested_Value"]
                    else 0.0,
                    axis=1,
                )
                fund_display["Allocation_%"] = (
                    fund_display["Current_Value"]
                    .div(total_investments)
                    .fillna(0.0)
                    * 100
                    if total_investments > 0
                    else 0.0
                )
                fund_display["Signal"] = "Not rated"
                st.dataframe(
                    style_returns(fund_display, theme=theme), hide_index=True
                )

        with fno_tab:
            st.info(
                "Options and futures are not separately classified by the "
                "connected broker yet."
            )


def _home_fragment_interval(
    now: datetime | None = None,
    interval: str = "30s",
) -> str | None:
    if not st.session_state.get("token") or not st.session_state.get("broker_state"):
        return None
    current = now or datetime.now(_IST)
    if current.tzinfo is None:
        current = current.replace(tzinfo=_IST)
    else:
        current = current.astimezone(_IST)
    if current.weekday() >= 5:
        return None
    market_time = current.time().replace(tzinfo=None)
    if not datetime_time(9, 15) <= market_time <= datetime_time(15, 30):
        return None
    return interval


def _render_home_fragment(
    function: Callable[..., None],
    interval: str,
    *args: Any,
) -> None:
    st.fragment(run_every=_home_fragment_interval(interval=interval))(function)(
        *args
    )


def _render_home_summary(
    balance: float,
    equity_holdings: pd.DataFrame,
    trading_positions: pd.DataFrame,
    mutual_funds: pd.DataFrame,
) -> None:
    _render_home_fragment(
        _render_home_summary_content,
        "60s",
        balance,
        equity_holdings,
        trading_positions,
        mutual_funds,
    )


def _render_home_holdings(
    equity_holdings: pd.DataFrame,
    trading_positions: pd.DataFrame,
    mutual_funds: pd.DataFrame,
) -> None:
    _render_home_fragment(
        _render_home_holdings_content,
        "30s",
        equity_holdings,
        trading_positions,
        mutual_funds,
    )


def sync_home_holdings_scanner_cache(
    equity_holdings: pd.DataFrame,
    trading_positions: pd.DataFrame,
    *,
    show_status: bool = True,
) -> None:
    holdings = []
    for frame in (equity_holdings, trading_positions):
        if not frame.empty:
            holdings.extend(frame.to_dict("records"))
    broker = str(st.session_state.get("broker_name") or "")
    holding_keys = sorted(
        key
        for holding in holdings
        if (key := holding_cache_key(holding, broker))
    )
    try:
        meta = (
            read_equity_scanner_meta("ALL_NSE_BSE")
            if turso_is_configured()
            else None
        )
    except Exception as error:
        log_failure("Home holdings scanner metadata read", error)
        st.session_state["home_scanner_read_error"] = (
            "Scanner signals are temporarily unavailable."
        )
        if show_status:
            st.caption(st.session_state["home_scanner_read_error"])
        return
    meta = meta if isinstance(meta, dict) else {}
    batch_id = str(meta.get("active_batch_id") or "").strip() or None
    previous_keys = st.session_state.get("home_scanner_holding_keys")
    published_at = meta.get("published_at_ist")
    st.session_state["home_scanner_published_at_ist"] = published_at
    if (
        st.session_state.get("home_scanner_batch_id") == batch_id
        and previous_keys == holding_keys
    ):
        scanner_features = st.session_state.get("home_scanner_features", {})
        if isinstance(scanner_features, dict):
            st.session_state["home_scanner_market_data_at"] = (
                _scanner_quote_updated_at(scanner_features)
            )
            _apply_current_scanner_decisions(scanner_features, batch_id)
        return
    features = load_scanner_features_for_holdings(
        holdings, active_batch_id=batch_id, broker=broker
    )
    st.session_state["home_scanner_features"] = features
    st.session_state["home_scanner_market_data_at"] = (
        _scanner_quote_updated_at(features)
    )
    _apply_current_scanner_decisions(features, batch_id)
    st.session_state["home_scanner_holding_keys"] = holding_keys
    st.session_state["home_scanner_batch_id"] = batch_id
    st.session_state.pop("home_scanner_read_error", None)


def render_home_workspace(
    balance: float,
    equity_holdings: pd.DataFrame,
    trading_positions: pd.DataFrame,
    mutual_funds: pd.DataFrame,
    *,
    live_prices: dict[str, float],
    live_prices_updated_at: datetime | None,
    run_portfolio_analysis: Callable[[], None],
    render_portfolio_review: Callable[[], None],
) -> None:
    _render_home_summary(
        balance, equity_holdings, trading_positions, mutual_funds
    )
    _render_home_holdings(
        equity_holdings,
        trading_positions,
        mutual_funds,
    )
    if live_prices:
        with st.expander("Live NSE quotes used for AI recommendations"):
            if live_prices_updated_at:
                st.caption(
                    "Broker-reported last traded prices, fetched for this analysis "
                    "at "
                    + live_prices_updated_at.strftime("%d %b %Y, %H:%M:%S IST")
                    + ". Prices are API quotes, not calculated estimates."
                )
            prices = pd.DataFrame(
                [
                    {"Ticker": ticker, "Live_Price": price}
                    for ticker, price in sorted(live_prices.items())
                ]
            )
            st.dataframe(prices, hide_index=True)
    render_analysis_brief(
        st.session_state.get("portfolio_overview_analysis"),
        title="AI Portfolio Analysis",
        placeholder=True,
        collapsible=True,
        portfolio_overview=True,
        run_analysis=run_portfolio_analysis,
        last_analyzed_at=st.session_state.get("portfolio_overview_timestamp"),
        analysis_metadata=st.session_state.get("portfolio_overview_metadata"),
        analysis_error=st.session_state.get("analysis_errors", {}).get(
            "portfolio_overview"
        ),
    )
    render_portfolio_review()
