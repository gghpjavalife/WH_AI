"""Equity holdings view."""

import streamlit as st
import pandas as pd

from .scanner import render_market_scanner


def build_equity_holdings_display(
    holdings: pd.DataFrame,
    total_investments: float | None = None,
) -> pd.DataFrame:
    display = holdings.copy()
    display["Investment"] = display["Qty"].abs() * display["Avg_Price"]
    calculated_market_value = display["Qty"].abs() * display["LTP"]
    if "Market_Value" in display:
        display["Market_Value"] = pd.to_numeric(
            display["Market_Value"], errors="coerce"
        ).fillna(calculated_market_value)
    else:
        display["Market_Value"] = calculated_market_value
    calculated_pnl = display["Qty"] * (
        display["LTP"] - display["Avg_Price"]
    )
    if "P&L" in display:
        display["P&L"] = pd.to_numeric(
            display["P&L"], errors="coerce"
        ).fillna(calculated_pnl)
    else:
        display["P&L"] = calculated_pnl
    calculated_return = display.apply(
        lambda row: row["P&L"] / row["Investment"] * 100
        if row["Investment"]
        else 0.0,
        axis=1,
    )
    if "Returns_%" in display:
        display["Returns_%"] = pd.to_numeric(
            display["Returns_%"], errors="coerce"
        ).fillna(calculated_return)
    else:
        display["Returns_%"] = calculated_return
    allocation_base = (
        float(total_investments)
        if total_investments is not None
        else float(display["Market_Value"].abs().sum())
    )
    display["Allocation_%"] = (
        display["Market_Value"].abs().div(allocation_base).fillna(0.0) * 100
        if allocation_base > 0
        else 0.0
    )
    return display


def render_equities_workspace(
    data_error: str | None,
    *,
    broker_connected: bool,
    symbols: list[str],
) -> None:
    if data_error:
        st.warning(data_error)
    render_market_scanner(
        broker_connected=broker_connected,
        scope="Equities",
        symbols=symbols,
    )
