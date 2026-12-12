"""Framework-independent scanner filter rules."""

from __future__ import annotations

from math import isfinite


def matches_scanner_filters(
    indicators: dict[str, float],
    *,
    minimum_price: float,
    maximum_price: float,
    minimum_rsi: float,
    maximum_rsi: float,
    minimum_average_volume: float,
    require_above_sma50: bool,
    minimum_relative_volume: float = 0.0,
    minimum_atr_pct: float = 0.0,
) -> bool:
    """Apply user-selected liquidity, price, momentum, and trend filters."""
    return (
        minimum_price <= indicators["price"] <= maximum_price
        and minimum_rsi <= indicators["rsi14"] <= maximum_rsi
        and (
            minimum_average_volume <= 0
            or indicators["average_volume_20"] >= minimum_average_volume
        )
        and (
            minimum_relative_volume <= 0
            or (
                isfinite(indicators.get("relative_volume", float("nan")))
                and indicators["relative_volume"] >= minimum_relative_volume
            )
        )
        and (
            minimum_atr_pct <= 0
            or (
                isfinite(indicators.get("atr_pct", float("nan")))
                and indicators["atr_pct"] >= minimum_atr_pct
            )
        )
        and (
            not require_above_sma50
            or indicators["price"] > indicators["sma50"]
        )
    )
