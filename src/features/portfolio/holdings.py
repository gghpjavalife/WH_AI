"""Framework-independent portfolio holding normalization."""

from __future__ import annotations

import math
from typing import Any

import pandas as pd


def _number(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _ticker_value(value: Any) -> str:
    if value is None or pd.isna(value):
        return ""
    return str(value).strip().upper()


def _text(value: Any, fallback: str = "") -> str:
    if value is None or pd.isna(value):
        return fallback
    text = str(value).strip()
    return text if text else fallback


def build_portfolio_holding_rows(
    equities: pd.DataFrame,
    trading_positions: pd.DataFrame,
    mutual_funds: pd.DataFrame,
) -> list[dict[str, Any]]:
    """Keep a small normalized view for summaries and tests."""
    rows = []
    for asset_type, frame, name_column, quantity_column, price_column in (
        ("Equity", equities, "Company", "Qty", "LTP"),
        ("Trading", trading_positions, "Company", "Qty", "LTP"),
        ("Mutual fund", mutual_funds, "Fund", "Units", "Latest_NAV"),
    ):
        for _, holding in frame.iterrows():
            ticker = _ticker_value(holding.get("Ticker"))
            quantity = _number(holding.get(quantity_column))
            price = _number(holding.get(price_column))
            cost = _number(
                holding.get("Avg_NAV")
                if asset_type == "Mutual fund"
                else holding.get("Avg_Price")
            )
            investment = abs(quantity) * cost
            profit_loss = (
                quantity * (price - cost)
                if asset_type in {"Equity", "Trading"}
                else abs(quantity) * (price - cost)
            )
            rows.append(
                {
                    "type": asset_type,
                    "name": _text(
                        holding.get(name_column), ticker or "Unnamed holding"
                    ),
                    "ticker": ticker,
                    "quantity": quantity,
                    "current_value": abs(quantity) * price,
                    "return_pct": profit_loss / investment * 100 if investment else 0.0,
                    "signal_key": ticker,
                    "nav_date": _text(holding.get("NAV_Date")),
                    "isin": _text(holding.get("ISIN")),
                }
            )
    return rows
