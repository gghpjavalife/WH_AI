"""Pure transformations for broker position views."""

from __future__ import annotations

import pandas as pd


def build_trading_position_metrics(
    trading_positions: pd.DataFrame,
    total_investments: float,
) -> pd.DataFrame:
    """Return a copy enriched with the Home trading table's existing metrics."""
    trading_display = trading_positions.copy()
    trading_display["Gross_Exposure"] = (
        trading_display["Qty"].abs() * trading_display["LTP"]
    )
    trading_display["P&L"] = trading_display["Qty"] * (
        trading_display["LTP"] - trading_display["Avg_Price"]
    )
    investment = trading_display["Qty"].abs() * trading_display["Avg_Price"]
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
    return trading_display
