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

from ..analysis.holdings import render_stock_holdings_table
from ..analysis.stock_context import holding_identity
from ..equities.workspace import build_equity_holdings_display
from ..portfolio.metrics import calculate_allocation
from ..shared.performance import style_returns
from .equity_portfolio import (
    build_portfolio_ai_payload,
    holding_research_metrics,
    portfolio_payload_hash,
)
from services.cloud import turso_is_configured
from core.config import configured_value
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
_PORTFOLIO_AI_HELP = (
    "Run holistic Stage 4 Gemini portfolio review across all holdings, weights, "
    "P&L, technicals, and fundamentals"
)


def _home_gemini_api_key() -> str:
    configured = configured_value("GEMINI_API_KEY", "")
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    for value in (
        st.session_state.get("user_gemini_api_key"),
        st.session_state.get("user_settings_ai_key_gemini"),
        (
            st.session_state.get("llm_provider_settings", {})
            .get("Gemini", {})
            .get("api_key")
            if isinstance(st.session_state.get("llm_provider_settings"), dict)
            else None
        ),
    ):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _render_portfolio_thesis_result(
    payload: dict[str, Any],
    thesis: dict[str, Any],
    holdings: pd.DataFrame,
) -> None:
    st.subheader("Portfolio AI Thesis")
    st.write(thesis["portfolio_health_summary"])
    col1, col2 = st.columns(2)
    col1.metric("Top-3 concentration", f"{thesis['top3_concentration_pct']:.1f}%")
    col2.markdown("**Cash deployment**")
    col2.write(thesis["cash_deployment_guidance"])
    exposures = thesis.get("sector_exposure", [])
    if exposures:
        st.caption(
            "Sector exposure · "
            + " · ".join(
                f"{item['sector']} {item['weight_pct']:.1f}%"
                for item in exposures
            )
        )
    st.dataframe(pd.DataFrame(thesis["action_plan"]), hide_index=True)
    if st.button(
        "Add Suggested Rebalance Orders to Cart",
        key="home_portfolio_rebalance_to_cart",
        type="primary",
        help=(
            "Suggested ADD quantities split a budget capped at 5% of portfolio "
            "value equally across ADD recommendations; TRIM sells 25% of each "
            "holding. Orders are staged in Cart and are not submitted."
        ),
    ):
        _add_suggested_rebalance_orders(payload, thesis, holdings)


def _add_suggested_rebalance_orders(
    payload: dict[str, Any],
    thesis: dict[str, Any],
    holdings: pd.DataFrame,
) -> None:
    cart = st.session_state.setdefault("stock_cart", [])
    if not isinstance(cart, list):
        raise TypeError("The session stock cart is invalid.")
    by_symbol = {
        str(row.get("Ticker") or "").upper()
        .removesuffix(".NS")
        .removesuffix(".BO")
        .removesuffix("-EQ"): row
        for row in holdings.to_dict("records")
    }
    positions = {
        item["symbol"]: item
        for item in payload.get("holdings", [])
        if isinstance(item, dict)
    }
    actions = thesis.get("action_plan", [])
    adds = [
        item
        for item in actions
        if isinstance(item, dict) and item.get("action") == "ADD"
    ]
    total_value = float(payload.get("total_portfolio_value") or 0)
    cash = max(0.0, float(payload.get("available_cash") or 0))
    add_budget = min(cash, total_value * 0.05)
    per_add_budget = add_budget / len(adds) if adds else 0
    existing = {
        str(item.get("id") or "").upper()
        for item in cart
        if isinstance(item, dict)
    }
    added = skipped = 0
    for action in actions:
        if not isinstance(action, dict):
            continue
        symbol = str(action.get("symbol") or "").upper()
        if action.get("action") not in {"ADD", "TRIM"}:
            continue
        holding = by_symbol.get(symbol)
        position = positions.get(symbol)
        if holding is None or position is None:
            continue
        broker_position = position.get("broker_position", {})
        quantity = int(abs(float(broker_position.get("qty") or 0)))
        price = float(broker_position.get("ltp") or 0)
        if action["action"] == "ADD":
            order_quantity = int(per_add_budget // price) if price > 0 else 0
            signed_quantity = order_quantity
        else:
            order_quantity = max(1, int(quantity * 0.25)) if quantity else 0
            signed_quantity = -min(order_quantity, quantity)
        if signed_quantity == 0:
            skipped += 1
            continue
        ticker = str(holding.get("Ticker") or symbol).upper()
        if ticker in existing:
            skipped += 1
            continue
        feature = st.session_state.get("home_scanner_features", {}).get(
            holding_cache_key(holding, str(st.session_state.get("broker_name") or ""))
        )
        details = {
            "ticker": ticker,
            "cartTicker": ticker,
            "label": str(holding.get("Company") or symbol),
            "signal": action["action"],
            "quantity": quantity,
            "holding_quantity": quantity,
            "price": price,
            "currency": "INR",
            "stockTicker": symbol,
            "exchange": str(position.get("exchange") or "NSE"),
            "is_fno": holding_research_metrics(
                holding, feature, total_value
            )["is_fno"],
        }
        cart.append(
            {
                "id": ticker,
                "ticker": ticker,
                "name": str(holding.get("Company") or symbol),
                "signal": action["action"],
                "quantity": signed_quantity,
                "holding_quantity": quantity,
                "stock_detail": {
                    "row": {
                        **details,
                        "ind": {},
                        "checks": [],
                        "pos": 0,
                        "total": 0,
                        "extraGroups": [],
                        "extraSections": [],
                    },
                    "config": {
                        "columns": [],
                        "rawCols": [],
                        "currency": "INR",
                    },
                },
            }
        )
        existing.add(ticker)
        added += 1
    if added:
        st.session_state["stock_cart_review"] = None
        st.toast(
            f"Added {added} suggested rebalance order(s) to Cart."
        )
    if skipped:
        st.info(
            f"Skipped {skipped} suggestion(s) with no safe whole-share quantity "
            "or an existing Cart entry."
        )
    if not added and not skipped:
        st.warning("No valid suggested rebalance orders were available.")


def _render_home_equity_pipeline_bar(
    equity_holdings: pd.DataFrame,
    scanner_features: dict[str, dict[str, Any]],
    total_portfolio_value: float,
    batch_id: str | None,
    trading_positions: pd.DataFrame | None = None,
    mutual_funds: pd.DataFrame | None = None,
    fno_positions: list[dict[str, Any]] | None = None,
) -> None:
    broker = str(st.session_state.get("broker_name") or "")
    records = equity_holdings.to_dict("records")
    trading_records = (
        trading_positions.to_dict("records")
        if isinstance(trading_positions, pd.DataFrame)
        else []
    )
    fund_records = (
        mutual_funds.to_dict("records")
        if isinstance(mutual_funds, pd.DataFrame)
        else []
    )
    available_cash = float(st.session_state.get("balance") or 0.0)
    payload = build_portfolio_ai_payload(
        records,
        scanner_features,
        broker=broker,
        available_cash=available_cash,
        active_batch_id=batch_id,
        total_portfolio_value=total_portfolio_value,
        trading_positions=trading_records,
        mutual_funds=fund_records,
        fno_positions=fno_positions or [],
    )
    result_hash = portfolio_payload_hash(payload, batch_id)
    st.session_state["home_portfolio_ai_current_hash"] = result_hash
    with st.container(horizontal=True, horizontal_alignment="right"):
        run_clicked = st.button(
            "Portfolio AI Thesis",
            key="home_portfolio_ai_thesis_button",
            type="primary",
            disabled=not (
                records
                or trading_records
                or fund_records
                or fno_positions
                or available_cash > 0
            ),
            help=_PORTFOLIO_AI_HELP,
            width="stretch",
        )
    if run_clicked:
        cache = st.session_state.setdefault("home_portfolio_ai_theses", {})
        if not isinstance(cache, dict):
            cache = {}
            st.session_state["home_portfolio_ai_theses"] = cache
        cached = cache.get(result_hash)
        if isinstance(cached, dict) and isinstance(cached.get("thesis"), dict):
            pass
        else:
            try:
                from services.stage4_ai_thesis import call_gemini_portfolio_thesis

                api_key = _home_gemini_api_key()
                if not api_key:
                    st.error(
                        "Configure a Gemini API key in AI settings before running "
                        "the Portfolio AI Thesis."
                    )
                else:
                    thesis = call_gemini_portfolio_thesis(payload, api_key)
                    cache[result_hash] = {
                        "batch_id": batch_id,
                        "thesis": thesis,
                    }
            except (RuntimeError, ValueError) as error:
                st.error(f"Portfolio AI Thesis failed: {error}")
    cache = st.session_state.get("home_portfolio_ai_theses", {})
    cached = cache.get(result_hash) if isinstance(cache, dict) else None
    if (
        isinstance(cached, dict)
        and isinstance(cached.get("thesis"), dict)
    ):
        _render_portfolio_thesis_result(
            payload, cached["thesis"], equity_holdings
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
        payload.pop("decision", None)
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
    total_portfolio_value = float(metrics["total_portfolio_value"])
    st.session_state["home_total_portfolio_value"] = total_portfolio_value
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
    total_portfolio_value = float(metrics["total_portfolio_value"])
    st.session_state["home_total_portfolio_value"] = total_portfolio_value
    if (
        st.session_state.get("token")
        and st.session_state.get("broker_state")
    ):
        sync_home_holdings_scanner_cache(equity_holdings, trading_positions)
    scanner_features = st.session_state.get("home_scanner_features", {})
    scanner_features = scanner_features if isinstance(scanner_features, dict) else {}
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
    raw_fno_positions = st.session_state.get(
        "fno_positions", st.session_state.get("derivatives_positions")
    )
    if isinstance(raw_fno_positions, pd.DataFrame):
        fno_records = raw_fno_positions.to_dict("records")
    elif isinstance(raw_fno_positions, list):
        fno_records = [
            dict(position)
            for position in raw_fno_positions
            if isinstance(position, dict)
        ]
    else:
        fno_records = []

    _render_home_equity_pipeline_bar(
        equity_holdings,
        scanner_features,
        total_portfolio_value,
        st.session_state.get("home_scanner_batch_id"),
        trading_positions=trading_positions,
        mutual_funds=mutual_funds,
        fno_positions=fno_records,
    )

    with st.container(key="home_holdings_tabs"):
        st.html(workspace_subtabs_css("home_holdings_tabs"))
        equity_tab, trading_tab, funds_tab, fno_tab = st.tabs(tab_labels)

        with equity_tab:
            if equity_holdings.empty:
                st.info("No equity holdings were returned by the connected broker.")
            else:
                equity_display = build_equity_holdings_display(
                    equity_holdings, total_portfolio_value
                )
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
    trading_positions: pd.DataFrame | None = None,
    *,
    show_status: bool = True,
) -> None:
    holdings = []
    for frame in (equity_holdings, trading_positions):
        if isinstance(frame, pd.DataFrame) and not frame.empty:
            holdings.extend(frame.to_dict("records"))
    broker = str(st.session_state.get("broker_name") or "")
    holding_keys = sorted(
        key
        for holding in holdings
        if (key := holding_cache_key(holding, broker))
    )
    previous_keys = st.session_state.get("home_scanner_holding_keys")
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
        st.session_state["home_scanner_cache_initialized"] = True
        st.session_state["home_scanner_holding_keys"] = holding_keys
        if show_status:
            st.caption(st.session_state["home_scanner_read_error"])
        return
    meta = meta if isinstance(meta, dict) else {}
    batch_id = str(meta.get("active_batch_id") or "").strip() or None
    published_at = meta.get("published_at_ist")
    st.session_state["home_scanner_published_at_ist"] = published_at
    if (
        st.session_state.get("home_scanner_batch_id") == batch_id
        and previous_keys == holding_keys
    ):
        st.session_state["home_scanner_cache_initialized"] = True
        scanner_features = st.session_state.get("home_scanner_features", {})
        if isinstance(scanner_features, dict):
            _apply_current_scanner_decisions(scanner_features, batch_id)
        return
    features = load_scanner_features_for_holdings(
        holdings, active_batch_id=batch_id, broker=broker
    )
    st.session_state["home_scanner_features"] = features
    _apply_current_scanner_decisions(features, batch_id)
    st.session_state["home_scanner_holding_keys"] = holding_keys
    st.session_state["home_scanner_batch_id"] = batch_id
    st.session_state["home_scanner_cache_initialized"] = True
    st.session_state.pop("home_scanner_read_error", None)


def render_home_workspace(
    balance: float,
    equity_holdings: pd.DataFrame,
    trading_positions: pd.DataFrame,
    mutual_funds: pd.DataFrame,
) -> None:
    _render_home_summary(
        balance, equity_holdings, trading_positions, mutual_funds
    )
    _render_home_holdings(
        equity_holdings,
        trading_positions,
        mutual_funds,
    )
