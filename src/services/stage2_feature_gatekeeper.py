"""In-memory technical feature calculation and deterministic Jev gatekeeping."""

from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field
from datetime import date
import math
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

STAGE2_PROGRESS_INTERVAL = 250
_IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True)
class GatekeeperConfig:
    """Deterministic thresholds for the first Jev candidate-filtering phase."""

    enable_min_last_price: bool = True
    min_last_price: float = 20.0
    enable_max_spread_pct: bool = True
    max_spread_pct: float = 0.75
    enable_min_daily_volume: bool = True
    min_daily_volume: int = 50_000
    enable_min_adx_trend: bool = True
    min_adx_trend: float = 18.0
    enable_max_choppiness_index: bool = True
    max_choppiness_index: float = 61.8
    enable_min_piotroski_score: bool = True
    min_piotroski_score: int = 4
    enable_min_altman_z_score: bool = True
    min_altman_z_score: float = 1.81
    enable_max_promoter_pledge_pct: bool = True
    max_promoter_pledge_pct: float = 25.0
    min_history_bars: int = 50

    def __post_init__(self) -> None:
        if self.min_history_bars < 50:
            raise ValueError("At least 50 history bars are required.")
        if self.max_spread_pct < 0 or self.min_daily_volume < 0:
            raise ValueError("Spread and volume thresholds must be nonnegative.")


@dataclass
class GatekeeperDecision:
    instrument_key: str
    symbol: str
    passed: bool
    signal_tier: str
    score: float
    reject_reasons: list[str] = field(default_factory=list)
    features: dict[str, Any] = field(default_factory=dict)
    investment_classification: dict[str, Any] = field(default_factory=dict)
    pass_short: bool = False
    pass_long: bool = False
    failed_short: list[str] = field(default_factory=list)
    failed_long: list[str] = field(default_factory=list)
    partial_data_warning: bool = False
    investment_tag: str = "REJECT"
    is_lender: bool = False
    market_regime_warning: bool = False
    fund_grade_label: str = "—"
    gate_why_reason: str = "—"
    piotroski_f: float | None = None
    altman_z: float | None = None
    promoter_pledge_pct: float | None = None


@dataclass
class Stage2BatchResult:
    """Outputs for the selected instruments, without any provider/network calls."""

    liquid_instrument_keys: list[str]
    decisions: list[GatekeeperDecision]


def _finite_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _key_token(value: Any) -> str:
    return "".join(character for character in str(value).lower() if character.isalnum())


def _metric_value(
    data: Mapping[str, Any],
    aliases: Sequence[str],
    *,
    percent: bool = False,
) -> float | None:
    alias_tokens = {_key_token(alias) for alias in aliases}
    fractional_percent_tokens = {
        _key_token(alias)
        for alias in (
            "returnOnAssets",
            "returnOnEquity",
            "quarterlyRevenueGrowth",
            "revenueGrowth",
            "quarterlyEarningsGrowth",
            "earningsGrowth",
            "capitalAdequacyRatio",
        )
    }

    def values(mapping: Mapping[str, Any]):
        for key, value in mapping.items():
            yield key, value
            if isinstance(value, Mapping):
                yield from values(value)

    for key, value in values(data):
        token = _key_token(key)
        if token not in alias_tokens:
            continue
        if isinstance(value, Mapping):
            raw_value = value.get("raw")
            value = raw_value if raw_value is not None else value.get("value")
        number = _finite_number(value)
        if number is None:
            continue
        if percent and token in fractional_percent_tokens:
            if token != _key_token("capitalAdequacyRatio") or abs(number) <= 1:
                number *= 100.0
        elif token == _key_token("debtToEquity"):
            number /= 100.0
        return number
    return None


def _is_lender(fundamentals: Mapping[str, Any]) -> bool:
    industry = _metric_text(fundamentals, ("industry",))
    if industry is None:
        return False
    industry = industry.lower()
    return any(
        keyword in industry
        for keyword in (
            "bank",
            "nbfc",
            "consumer finance",
            "housing finance",
            "microfinance",
            "credit",
        )
    )


def _metric_text(data: Mapping[str, Any], aliases: Sequence[str]) -> str | None:
    alias_tokens = {_key_token(alias) for alias in aliases}

    def values(mapping: Mapping[str, Any]):
        for key, value in mapping.items():
            yield key, value
            if isinstance(value, Mapping):
                yield from values(value)

    for key, value in values(data):
        if _key_token(key) in alias_tokens and isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _investment_check(
    checks: list[tuple[str, bool]],
    missing: list[str],
    name: str,
    passed: bool | None,
) -> None:
    if passed is None:
        missing.append(name)
    else:
        checks.append((name, passed))


def evaluate_investment_classification(
    live_quote: Mapping[str, Any] | None,
    tech_features: Mapping[str, Any] | None,
    fundamentals: Mapping[str, Any] | None,
    market_regime: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate independent short- and long-horizon investment rules."""
    quote = live_quote if isinstance(live_quote, Mapping) else {}
    features = tech_features if isinstance(tech_features, Mapping) else {}
    fundamentals = fundamentals if isinstance(fundamentals, Mapping) else {}
    market_regime = market_regime if isinstance(market_regime, Mapping) else {}
    is_lender = _is_lender(fundamentals)
    short_checks: list[tuple[str, bool]] = []
    long_checks: list[tuple[str, bool]] = []
    missing: list[str] = []
    nifty_price = _finite_number(
        market_regime.get("nifty_price", market_regime.get("close"))
    )
    nifty_dma_200 = _finite_number(
        market_regime.get("nifty_dma_200", market_regime.get("dma_200"))
    )
    market_regime_pass = (
        nifty_price > nifty_dma_200
        if nifty_price is not None and nifty_dma_200 is not None
        else None
    )
    _investment_check(
        short_checks,
        missing,
        "broad_market_regime",
        market_regime_pass,
    )
    for field in ("sector", "industry"):
        if _metric_text(fundamentals, (field,)) is None:
            missing.append(field)

    current_price = _finite_number(quote.get("last_price"))
    if current_price is None:
        current_price = _finite_number(features.get("last_price"))
    dma_200 = _finite_number(features.get("dma_200"))
    if dma_200 is None:
        dma_200 = _finite_number(features.get("sma_200"))
    _investment_check(
        short_checks,
        missing,
        "structural_trend",
        current_price > dma_200 if current_price is not None and dma_200 is not None else None,
    )

    sales_growth = _metric_value(
        fundamentals,
        (
            "quarterly_yoy_sales_growth_pct",
            "quarterly_sales_growth_yoy_pct",
            "quarterly_revenue_growth_yoy_pct",
            "sales_growth_yoy_pct",
            "revenue_growth_yoy_pct",
            "quarterlyRevenueGrowth",
            "revenueGrowth",
        ),
        percent=True,
    )
    profit_growth = _metric_value(
        fundamentals,
        (
            "quarterly_yoy_net_profit_growth_pct",
            "quarterly_pat_growth_yoy_pct",
            "quarterly_profit_growth_yoy_pct",
            "net_profit_growth_yoy_pct",
            "quarterlyEarningsGrowth",
            "earningsGrowth",
        ),
        percent=True,
    )
    operating_profit_growth = _metric_value(
        fundamentals,
        (
            "quarterly_yoy_operating_profit_growth_pct",
            "quarterly_operating_profit_growth_yoy_pct",
            "quarterly_ebit_growth_yoy_pct",
            "quarterly_ebitda_growth_yoy_pct",
            "operating_profit_growth_yoy_pct",
            "ebit_growth_yoy_pct",
        ),
        percent=True,
    )
    _investment_check(short_checks, missing, "quarterly_sales_growth", sales_growth >= 12 if sales_growth is not None else None)
    _investment_check(short_checks, missing, "quarterly_pat_growth", profit_growth >= 15 if profit_growth is not None else None)
    _investment_check(short_checks, missing, "quarterly_operating_profit_growth", operating_profit_growth >= 10 if operating_profit_growth is not None else None)

    peg = _metric_value(fundamentals, ("peg_ratio", "pegRatio"))
    if peg is not None:
        valuation_pass: bool | None = 0 < peg <= 1.5
    else:
        missing.append("peg_ratio")
        forward_pe = _metric_value(fundamentals, ("forward_pe", "forwardPE"))
        valuation_pass = (
            forward_pe <= 25
            if forward_pe is not None and profit_growth is not None and profit_growth > 20
            else False
            if profit_growth is not None and profit_growth <= 20
            else None
        )
    _investment_check(short_checks, missing, "growth_valuation", valuation_pass)

    volume = _finite_number(quote.get("volume"))
    turnover = current_price * volume if current_price is not None and volume is not None else None
    _investment_check(short_checks, missing, "daily_rupee_turnover", turnover >= 10_000_000 if turnover is not None else None)
    pledge = _metric_value(
        fundamentals,
        ("promoter_pledge_pct", "promoter_pledge", "promoterPledgePct"),
    )
    _investment_check(short_checks, missing, "short_term_promoter_pledge", pledge <= 15 if pledge is not None else None)

    sales_cagr = _metric_value(
        fundamentals,
        ("sales_cagr_3y_pct", "three_year_sales_cagr_pct", "sales_3y_cagr_pct"),
        percent=True,
    )
    profit_cagr = _metric_value(
        fundamentals,
        ("profit_cagr_3y_pct", "three_year_profit_cagr_pct", "pat_3y_cagr_pct"),
        percent=True,
    )
    _investment_check(long_checks, missing, "three_year_sales_cagr", sales_cagr >= 10 if sales_cagr is not None else None)
    _investment_check(long_checks, missing, "three_year_profit_cagr", profit_cagr >= 12 if profit_cagr is not None else None)

    if is_lender:
        roa = _metric_value(fundamentals, ("roa_pct", "return_on_assets_pct", "returnOnAssets"), percent=True)
        net_npa = _metric_value(fundamentals, ("net_npa_pct", "net_npa", "netNpa"))
        _investment_check(long_checks, missing, "lender_roa", roa >= 1.2 if roa is not None else None)
        _investment_check(long_checks, missing, "lender_net_npa", net_npa <= 1.2 if net_npa is not None else None)
        car = _metric_value(
            fundamentals,
            ("capital_adequacy_ratio_pct", "car_pct", "capitalAdequacyRatio"),
            percent=True,
        )
        _investment_check(long_checks, missing, "capital_adequacy_ratio", car >= 15 if car is not None else None)
        current_valuation = _metric_value(fundamentals, ("price_to_book", "priceToBook", "pb_ratio"))
        median_valuation = _metric_value(
            fundamentals,
            ("five_year_median_pb", "pb_5y_median", "price_to_book_5y_median"),
        )
    else:
        roce = _metric_value(fundamentals, ("roce_pct", "return_on_capital_employed_pct", "roce"), percent=True)
        roe = _metric_value(fundamentals, ("roe_pct", "return_on_equity_pct", "returnOnEquity"), percent=True)
        if roce is not None:
            efficiency = roce >= 15
        else:
            if roe is None:
                missing.append("capital_efficiency_roce_or_roe")
                efficiency = None
            else:
                missing.append("capital_efficiency_roce")
                efficiency = roe >= 15
        if roce is not None or roe is not None:
            long_checks.append(("capital_efficiency", bool(efficiency)))
        debt_to_equity = _metric_value(
            fundamentals,
            ("debt_to_equity", "debtToEquity"),
        )
        _investment_check(
            long_checks,
            missing,
            "debt_to_equity",
            debt_to_equity <= 0.6 if debt_to_equity is not None else None,
        )
        ocf_pat = _metric_value(
            fundamentals,
            ("ocf_to_pat_3y", "three_year_ocf_pat_ratio", "cumulative_ocf_pat_ratio"),
        )
        if ocf_pat is None:
            ocf = _metric_value(fundamentals, ("operating_cash_flow_3y", "cumulative_operating_cash_flow_3y"))
            pat = _metric_value(fundamentals, ("cumulative_pat_3y", "pat_3y_cumulative"))
            if ocf is not None and pat is not None and pat != 0:
                ocf_pat = ocf / pat
        _investment_check(long_checks, missing, "three_year_ocf_pat", ocf_pat >= 0.8 if ocf_pat is not None else None)
        current_valuation = _metric_value(fundamentals, ("trailing_pe", "trailingPE", "current_pe", "pe_ratio"))
        median_valuation = _metric_value(
            fundamentals,
            ("five_year_median_pe", "pe_5y_median", "price_earnings_5y_median"),
        )

    _investment_check(
        long_checks,
        missing,
        "long_term_promoter_pledge",
        pledge <= 5 if pledge is not None else None,
    )
    valuation_pass = (
        current_valuation <= 1.2 * median_valuation
        if current_valuation is not None and median_valuation is not None
        else None
    )
    _investment_check(long_checks, missing, "five_year_median_valuation", valuation_pass)

    def bucket_passes(checks: list[tuple[str, bool]]) -> bool:
        return bool(checks) and sum(passed for _, passed in checks) / len(checks) >= 0.8

    pass_short = bucket_passes(short_checks) and market_regime_pass is not False
    pass_long = bucket_passes(long_checks)
    tag = (
        "SHORT + LONG"
        if pass_short and pass_long
        else "SHORT-TERM"
        if pass_short
        else "LONG-TERM"
        if pass_long
        else "REJECT"
    )
    return {
        "pass_short": pass_short,
        "pass_long": pass_long,
        "failed_short": [name for name, passed in short_checks if not passed],
        "failed_long": [name for name, passed in long_checks if not passed],
        "partial_data_warning": bool(missing),
        "market_regime_warning": market_regime_pass is False,
        "nifty_price": nifty_price,
        "nifty_dma_200": nifty_dma_200,
        "is_lender": is_lender,
        "investment_tag": tag,
        "short_checks_passed": sum(passed for _, passed in short_checks),
        "short_checks_available": len(short_checks),
        "long_checks_passed": sum(passed for _, passed in long_checks),
        "long_checks_available": len(long_checks),
        "missing_metrics": list(dict.fromkeys(missing)),
    }


def _investment_decision_fields(classification: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "investment_classification": dict(classification),
        "pass_short": bool(classification.get("pass_short")),
        "pass_long": bool(classification.get("pass_long")),
        "failed_short": list(classification.get("failed_short") or []),
        "failed_long": list(classification.get("failed_long") or []),
        "partial_data_warning": bool(classification.get("partial_data_warning")),
        "investment_tag": str(classification.get("investment_tag") or "REJECT"),
        "is_lender": bool(classification.get("is_lender")),
        "market_regime_warning": bool(classification.get("market_regime_warning")),
        "fund_grade_label": fundamental_grade_label(
            classification.get("piotroski_f"), classification.get("altman_z")
        ),
        "piotroski_f": _finite_number(classification.get("piotroski_f")),
        "altman_z": _finite_number(classification.get("altman_z")),
        "promoter_pledge_pct": _finite_number(
            classification.get("promoter_pledge_pct")
        ),
    }


def _normalized_key(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip().upper().replace(":", "|")


def select_liquid_universe(
    stage0_universe: Sequence[Mapping[str, Any]],
    prior_metrics: Mapping[str, Mapping[str, Any]] | None = None,
    max_instruments: int = 2500,
    min_avg_turnover_inr: float = 5_000_000.0,
    *,
    deduplicate_issuers: bool = True,
) -> list[str]:
    """Select a deterministic capped equity universe, preferring liquid listings.

    Turnover is used as a hard floor and ranking signal when it is available.
    Without turnover history, eligible NSE listings rank before BSE listings.
    Duplicate listings sharing an ISIN resolve to the highest turnover listing,
    or NSE when neither listing has a turnover observation.
    """
    if max_instruments < 0:
        raise ValueError("Maximum instruments must be nonnegative.")
    if min_avg_turnover_inr < 0:
        raise ValueError("Minimum turnover must be nonnegative.")
    prior_metrics = prior_metrics or {}

    by_issuer: dict[str, tuple[float, int, str]] = {}
    candidates = []
    for item in stage0_universe:
        if not isinstance(item, Mapping):
            continue
        key = _normalized_key(item.get("instrument_key") or item.get("key"))
        if key is None:
            continue
        segment = str(item.get("segment") or item.get("exchange") or "").strip().upper()
        if segment not in {"NSE_EQ", "BSE_EQ", "NSE", "BSE"}:
            continue
        if str(item.get("instrument_type") or "EQ").strip().upper() != "EQ":
            continue

        metric = prior_metrics.get(key) or prior_metrics.get(
            str(item.get("instrument_key") or item.get("key"))
        ) or {}
        if not isinstance(metric, Mapping):
            metric = {}
        turnover = _finite_number(metric.get("avg_20d_turnover"))
        if turnover is not None and turnover < min_avg_turnover_inr:
            continue
        exchange_priority = 1 if segment in {"NSE_EQ", "NSE"} else 0
        rank_turnover = turnover if turnover is not None else -1.0

        isin = str(item.get("isin") or "").strip().upper()
        issuer_key = f"ISIN:{isin}" if isin else f"KEY:{key}"
        candidate = (rank_turnover, exchange_priority, key)
        if not deduplicate_issuers:
            candidates.append(candidate)
            continue
        current = by_issuer.get(issuer_key)
        if current is None or (
            candidate[0] > current[0]
            or candidate[0] == current[0]
            and candidate[1] > current[1]
            or candidate[:2] == current[:2]
            and candidate[2] < current[2]
        ):
            by_issuer[issuer_key] = candidate

    ranked = sorted(
        candidates if not deduplicate_issuers else by_issuer.values(),
        key=lambda candidate: (-candidate[0], -candidate[1], candidate[2]),
    )
    return [candidate[2] for candidate in ranked[:max_instruments]]


def _history_frame(history_df: pd.DataFrame) -> pd.DataFrame:
    column_lookup = {str(column).strip().lower(): column for column in history_df.columns}
    required = ("open", "high", "low", "close", "volume")
    missing = [column for column in required if column not in column_lookup]
    if missing:
        raise ValueError(f"History is missing required columns: {', '.join(missing)}.")
    frame = history_df.loc[:, [column_lookup[column] for column in required]].copy()
    frame.columns = list(required)
    date_column = next(
        (
            column_lookup[name]
            for name in ("date", "trade_date", "timestamp", "time")
            if name in column_lookup
        ),
        None,
    )
    if date_column is not None:
        frame.index = pd.to_datetime(history_df[date_column], errors="coerce")
    elif not isinstance(history_df.index, pd.RangeIndex):
        frame.index = history_df.index
    for column in required:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame = frame.replace([np.inf, -np.inf], np.nan)
    frame = frame.dropna(subset=["open", "high", "low", "close"])
    if frame.empty:
        return frame
    valid_prices = (
        frame[["open", "high", "low", "close"]].gt(0).all(axis=1)
        & frame["high"].ge(frame[["open", "low", "close"]].max(axis=1))
        & frame["low"].le(frame[["open", "high", "close"]].min(axis=1))
        & frame["volume"].fillna(0).ge(0)
    )
    return frame.loc[valid_prices]


def _append_or_update_live_candle(
    frame: pd.DataFrame, live_quote: Mapping[str, Any]
) -> pd.DataFrame:
    last_price = _finite_number(live_quote.get("last_price"))
    if last_price is None or last_price <= 0:
        return frame

    open_price = _finite_number(live_quote.get("open")) or last_price
    high_price = _finite_number(live_quote.get("high")) or last_price
    low_price = _finite_number(live_quote.get("low")) or last_price
    volume = _finite_number(live_quote.get("volume"))
    live_row = {
        "open": open_price,
        "high": max(high_price, open_price, last_price),
        "low": min(low_price, open_price, last_price),
        "close": last_price,
        "volume": volume if volume is not None and volume >= 0 else 0.0,
    }

    date_value = live_quote.get("timestamp") or live_quote.get("last_trade_time")
    if date_value is not None and len(frame):
        live_date = _ist_calendar_date(date_value)
        history_date = _ist_calendar_date(frame.index[-1])
        if live_date is not None and history_date is not None:
            if live_date == history_date:
                for column, value in live_row.items():
                    frame.iloc[-1, frame.columns.get_loc(column)] = value
                return frame.reset_index(drop=True)
    return pd.concat([frame, pd.DataFrame([live_row])], ignore_index=True)


def _ist_calendar_date(value: Any) -> date | None:
    try:
        if isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(
            value, bool
        ):
            unit = "ms" if abs(float(value)) >= 100_000_000_000 else "s"
            timestamp = pd.to_datetime(value, unit=unit, utc=True, errors="coerce")
        else:
            timestamp = pd.to_datetime(value, errors="coerce")
        if pd.isna(timestamp):
            return None
        if timestamp.tzinfo is not None:
            timestamp = timestamp.tz_convert(_IST)
        return timestamp.date()
    except (TypeError, ValueError, OverflowError):
        return None


def _latest_number(series: pd.Series) -> float | None:
    if series.empty:
        return None
    return _finite_number(series.iloc[-1])


def _rounded(value: float | None, digits: int = 2) -> float | None:
    return round(value, digits) if value is not None else None


def compute_22_technical_features(
    history_df: pd.DataFrame | None,
    live_quote: Mapping[str, Any] | None = None,
    *,
    min_history_bars: int = 50,
) -> dict[str, Any] | None:
    """Calculate 22 technical features from local candles and an optional quote.

    The live quote replaces today's last daily candle when timestamps identify
    the same date; otherwise it is appended as a new latest candle.
    """
    if min_history_bars < 1:
        raise ValueError("Minimum history bars must be positive.")
    if history_df is None or not isinstance(history_df, pd.DataFrame) or history_df.empty:
        return None
    if (
        history_df.attrs.get("_normalized_ohlcv") is True
        and tuple(history_df.columns)
        == ("open", "high", "low", "close", "volume")
    ):
        frame = history_df
    else:
        frame = _history_frame(history_df)
    if frame.empty:
        return None
    if live_quote is not None:
        frame = _append_or_update_live_candle(frame.copy(), live_quote)
    if len(frame) < min_history_bars:
        return None

    close, high, low, volume = (
        frame[name].astype(float) for name in ("close", "high", "low", "volume")
    )
    sma_20 = close.rolling(20, min_periods=20).mean()
    sma_50 = close.rolling(50, min_periods=50).mean()
    sma_200 = close.rolling(200, min_periods=50).mean()
    ema_21 = close.ewm(span=21, adjust=False).mean()

    ema_12 = close.ewm(span=12, adjust=False).mean()
    ema_26 = close.ewm(span=26, adjust=False).mean()
    macd_line = ema_12 - ema_26
    macd_signal = macd_line.ewm(span=9, adjust=False).mean()
    macd_hist = macd_line - macd_signal

    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    relative_strength = gain / loss.replace(0, np.nan)
    rsi_14 = (100 - 100 / (1 + relative_strength)).fillna(50.0).clip(0, 100)
    rsi_14 = rsi_14.mask(loss.eq(0) & gain.gt(0), 100.0)
    rsi_14 = rsi_14.mask(loss.eq(0) & gain.eq(0), 50.0)

    bb_std = close.rolling(20, min_periods=20).std()
    bb_upper = sma_20 + 2.0 * bb_std
    bb_lower = sma_20 - 2.0 * bb_std
    bb_width = (bb_upper - bb_lower) / sma_20.replace(0, np.nan) * 100.0

    previous_close = close.shift(1)
    true_range = pd.concat(
        [
            high - low,
            (high - previous_close).abs(),
            (low - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr_14 = true_range.ewm(alpha=1 / 14, adjust=False).mean()
    atr_window = atr_14.tail(100).dropna()
    atr_percentile = (
        float((atr_window <= atr_window.iloc[-1]).mean() * 100)
        if len(atr_window) >= 20
        else None
    )

    keltner_upper = sma_20 + 1.5 * atr_14
    keltner_lower = sma_20 - 1.5 * atr_14
    squeeze_alert = None
    if all(
        value is not None
        for value in (
            _latest_number(bb_upper),
            _latest_number(bb_lower),
            _latest_number(keltner_upper),
            _latest_number(keltner_lower),
        )
    ):
        squeeze_alert = bool(
            bb_upper.iloc[-1] < keltner_upper.iloc[-1]
            and bb_lower.iloc[-1] > keltner_lower.iloc[-1]
        )

    up_move = high.diff()
    down_move = -low.diff()
    plus_dm = pd.Series(
        np.where((up_move > down_move) & (up_move > 0), up_move, 0.0),
        index=frame.index,
    )
    minus_dm = pd.Series(
        np.where((down_move > up_move) & (down_move > 0), down_move, 0.0),
        index=frame.index,
    )
    plus_di = 100 * plus_dm.ewm(alpha=1 / 14, adjust=False).mean() / atr_14.replace(0, np.nan)
    minus_di = 100 * minus_dm.ewm(alpha=1 / 14, adjust=False).mean() / atr_14.replace(0, np.nan)
    directional_sum = (plus_di + minus_di).replace(0, np.nan)
    dx = (100 * (plus_di - minus_di).abs() / directional_sum).fillna(0.0)
    adx_14 = dx.ewm(alpha=1 / 14, adjust=False).mean()

    atr_sum_14 = true_range.rolling(14, min_periods=14).sum()
    high_14 = high.rolling(14, min_periods=14).max()
    low_14 = low.rolling(14, min_periods=14).min()
    high_low_range = (high_14 - low_14).replace(0, np.nan)
    choppiness_14 = (
        100 * np.log10(atr_sum_14 / high_low_range) / np.log10(14.0)
    )

    typical_price = (high + low + close) / 3.0
    raw_money_flow = typical_price * volume.fillna(0)
    positive_flow = raw_money_flow.where(typical_price > typical_price.shift(1), 0.0)
    negative_flow = raw_money_flow.where(typical_price < typical_price.shift(1), 0.0)
    positive_sum = positive_flow.rolling(14, min_periods=14).sum()
    negative_sum = negative_flow.rolling(14, min_periods=14).sum()
    money_ratio = positive_sum / negative_sum.replace(0, np.nan)
    mfi_14 = (100 - 100 / (1 + money_ratio)).fillna(50.0)
    mfi_14 = mfi_14.mask(negative_sum.eq(0) & positive_sum.gt(0), 100.0)
    mfi_14 = mfi_14.mask(negative_sum.eq(0) & positive_sum.eq(0), 50.0)

    vpt = (
        (close - previous_close) / previous_close.replace(0, np.nan)
    ).fillna(0.0).mul(volume.fillna(0)).cumsum()
    average_volume_20 = volume.rolling(20, min_periods=20).mean()
    rvol_20 = volume / average_volume_20.replace(0, np.nan)
    stochastic_k = (close - low_14) / high_low_range * 100
    roc_10 = (close - close.shift(10)) / close.shift(10).replace(0, np.nan) * 100
    high_252 = high.rolling(252, min_periods=50).max()
    distance_52w_high = (close - high_252) / high_252.replace(0, np.nan) * 100

    last_close = _latest_number(close)
    vwap = _finite_number(live_quote.get("vwap")) if live_quote is not None else None
    if vwap is None:
        vwap = last_close

    return {
        "last_price": _rounded(last_close),
        "sma_20": _rounded(_latest_number(sma_20)),
        "sma_50": _rounded(_latest_number(sma_50)),
        "sma_200": _rounded(_latest_number(sma_200)),
        "ema_21": _rounded(_latest_number(ema_21)),
        "macd_line": _rounded(_latest_number(macd_line), 4),
        "macd_signal": _rounded(_latest_number(macd_signal), 4),
        "macd_hist": _rounded(_latest_number(macd_hist), 4),
        "rsi_14": _rounded(_latest_number(rsi_14)),
        "bb_upper": _rounded(_latest_number(bb_upper)),
        "bb_lower": _rounded(_latest_number(bb_lower)),
        "bb_width_pct": _rounded(_latest_number(bb_width)),
        "atr_14": _rounded(_latest_number(atr_14)),
        "atr_percentile": _rounded(atr_percentile, 1),
        "squeeze_alert": squeeze_alert,
        "adx_14": _rounded(_latest_number(adx_14)),
        "choppiness_14": _rounded(_latest_number(choppiness_14)),
        "mfi_14": _rounded(_latest_number(mfi_14)),
        "vpt": _rounded(_latest_number(vpt)),
        "rvol_20": _rounded(_latest_number(rvol_20)),
        "stoch_k": _rounded(_latest_number(stochastic_k)),
        "roc_10": _rounded(_latest_number(roc_10)),
        "dist_52w_high_pct": _rounded(_latest_number(distance_52w_high)),
        "vwap": _rounded(vwap),
        "above_vwap": last_close >= vwap if last_close is not None and vwap is not None else None,
    }


def _fundamental_value(fundamentals: Mapping[str, Any], name: str) -> Any:
    if name in fundamentals:
        return fundamentals[name]
    key_statistics = fundamentals.get("defaultKeyStatistics")
    if name == "piotroski_f_score" and isinstance(key_statistics, Mapping):
        return key_statistics.get("piotroskiFScore")
    return None


def evaluate_jev_gatekeeper(
    instrument_key: str,
    symbol: str,
    live_quote: Mapping[str, Any] | None,
    tech_features: Mapping[str, Any] | None,
    fundamentals: Mapping[str, Any] | None = None,
    config: GatekeeperConfig = GatekeeperConfig(),
    market_regime: Mapping[str, Any] | None = None,
) -> GatekeeperDecision:
    """Apply deterministic microstructure, trend and available-solvency gates."""
    fundamentals = fundamentals or {}
    investment = evaluate_investment_classification(
        live_quote, tech_features, fundamentals
    )
    investment["piotroski_f"] = _finite_number(
        _fundamental_value(fundamentals or {}, "piotroski_f_score")
    )
    investment["altman_z"] = _finite_number(
        _fundamental_value(fundamentals or {}, "altman_z_score")
    )
    investment["promoter_pledge_pct"] = _finite_number(
        _fundamental_value(fundamentals or {}, "promoter_pledge_pct")
    )
    if not live_quote or _finite_number(live_quote.get("last_price")) is None:
        return GatekeeperDecision(
            instrument_key,
            symbol,
            False,
            "REJECTED",
            0.0,
            ["MISSING_LIVE_QUOTE"],
            **_investment_decision_fields(investment),
        )
    if not tech_features:
        return GatekeeperDecision(
            instrument_key,
            symbol,
            False,
            "REJECTED",
            0.0,
            ["INSUFFICIENT_HISTORY"],
            **_investment_decision_fields(investment),
        )

    reasons: list[str] = []
    last_price = _finite_number(live_quote.get("last_price"))
    spread = _finite_number(live_quote.get("bid_ask_spread_pct"))
    volume = _finite_number(live_quote.get("volume"))
    if live_quote.get("is_circuit_locked") is True:
        reasons.append("CIRCUIT_LOCKED")
    if (
        config.enable_min_last_price
        and last_price is not None
        and last_price < config.min_last_price
    ):
        reasons.append(f"PENNY_PRICE<{config.min_last_price}")
    if config.enable_max_spread_pct and (spread is None or spread < 0):
        reasons.append("MISSING_SPREAD")
    elif config.enable_max_spread_pct and spread > config.max_spread_pct:
        reasons.append(f"WIDE_SPREAD>{config.max_spread_pct}%")
    if (
        config.enable_min_daily_volume
        and (volume is None or volume < config.min_daily_volume)
    ):
        reasons.append(f"LOW_VOLUME<{config.min_daily_volume}")

    adx = _finite_number(tech_features.get("adx_14"))
    choppiness = _finite_number(tech_features.get("choppiness_14"))
    if config.enable_min_adx_trend and adx is None:
        reasons.append("MISSING_ADX_FEATURE")
    elif config.enable_min_adx_trend and adx < config.min_adx_trend:
        reasons.append(f"WEAK_TREND_ADX<{config.min_adx_trend}")
    if config.enable_max_choppiness_index and choppiness is None:
        reasons.append("MISSING_CHOPPINESS_FEATURE")
    elif (
        config.enable_max_choppiness_index
        and choppiness > config.max_choppiness_index
    ):
        reasons.append(f"CHOPPY_REGIME>{config.max_choppiness_index}")

    f_score = _finite_number(_fundamental_value(fundamentals, "piotroski_f_score"))
    z_score = _finite_number(_fundamental_value(fundamentals, "altman_z_score"))
    pledge = _finite_number(_fundamental_value(fundamentals, "promoter_pledge_pct"))
    if (
        not investment["is_lender"]
        and
        config.enable_min_piotroski_score
        and f_score is not None
        and f_score < config.min_piotroski_score
    ):
        reasons.append(f"WEAK_PIOTROSKI<{config.min_piotroski_score}")
    if (
        not investment["is_lender"]
        and
        config.enable_min_altman_z_score
        and z_score is not None
        and z_score < config.min_altman_z_score
    ):
        reasons.append(f"DISTRESS_ALTMAN_Z<{config.min_altman_z_score}")
    if (
        config.enable_max_promoter_pledge_pct
        and pledge is not None
        and pledge > config.max_promoter_pledge_pct
    ):
        reasons.append(f"HIGH_PLEDGE>{config.max_promoter_pledge_pct}%")

    if reasons:
        return GatekeeperDecision(
            instrument_key=instrument_key,
            symbol=symbol,
            passed=False,
            signal_tier="REJECTED",
            score=0.0,
            reject_reasons=reasons,
            features=dict(tech_features),
            **_investment_decision_fields(investment),
        )

    score = 50.0
    tests = (
        (_finite_number(tech_features.get("last_price")), _finite_number(tech_features.get("sma_50")), 10.0),
        (_finite_number(tech_features.get("sma_50")), _finite_number(tech_features.get("sma_200")), 10.0),
        (_finite_number(tech_features.get("macd_hist")), 0.0, 8.0),
        (_finite_number(tech_features.get("rsi_14")), 50.0, 0.0),
    )
    if tests[0][0] is not None and tests[0][1] is not None and tests[0][0] > tests[0][1]:
        score += tests[0][2]
    if tests[1][0] is not None and tests[1][1] is not None and tests[1][0] > tests[1][1]:
        score += tests[1][2]
    if tests[2][0] is not None and tests[2][0] > 0:
        score += tests[2][2]
    rsi = _finite_number(tech_features.get("rsi_14"))
    if rsi is not None and 50 <= rsi <= 70:
        score += 8.0
    if tech_features.get("above_vwap") is True:
        score += 7.0
    relative_volume = _finite_number(tech_features.get("rvol_20"))
    if relative_volume is not None and relative_volume >= 1.2:
        score += 7.0
    score = min(100.0, round(score, 1))
    positive_checks = _positive_indicator_count(tech_features)
    signal = map_jev_signal(
        positive_checks,
        relative_volume,
        investment.get("investment_tag"),
        True,
    )
    if signal == "REJECTED":
        reasons = (
            ["HORIZON_REJECT"]
            if investment.get("investment_tag") == "REJECT"
            else [f"POSITIVE_CHECKS<{8}"]
        )
        return GatekeeperDecision(
            instrument_key=instrument_key,
            symbol=symbol,
            passed=False,
            signal_tier="REJECTED",
            score=score,
            reject_reasons=reasons,
            features=dict(tech_features),
            **_investment_decision_fields(investment),
        )
    tier = {
        "STRONG BUY": "STRONG_BUY",
        "BUY": "BUY",
        "WATCH": "WATCH",
    }[signal]
    return GatekeeperDecision(
        instrument_key=instrument_key,
        symbol=symbol,
        passed=True,
        signal_tier=tier,
        score=score,
        features=dict(tech_features),
        **_investment_decision_fields(investment),
    )


def run_stage2_batch(
    stage0_universe: Sequence[Mapping[str, Any]],
    live_quotes: Mapping[str, Mapping[str, Any]],
    history_by_instrument: Mapping[str, pd.DataFrame],
    fundamentals_by_symbol: Mapping[str, Mapping[str, Any]] | None = None,
    prior_metrics: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    max_instruments: int = 2500,
    min_avg_turnover_inr: float = 5_000_000.0,
    config: GatekeeperConfig = GatekeeperConfig(),
    session_state: MutableMapping[str, Any] | None = None,
    market_regime: Mapping[str, Any] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    deduplicate_issuers: bool = True,
) -> Stage2BatchResult:
    """Run Stage 2 using caller-supplied local snapshots only.

    Histories, live quotes, fundamentals and prior turnover metrics are inputs;
    this function intentionally performs no reads or requests against providers.
    """
    keys = select_liquid_universe(
        stage0_universe,
        prior_metrics,
        max_instruments=max_instruments,
        min_avg_turnover_inr=min_avg_turnover_inr,
        deduplicate_issuers=deduplicate_issuers,
    )
    universe_by_key = {
        _normalized_key(item.get("instrument_key") or item.get("key")): item
        for item in stage0_universe
        if isinstance(item, Mapping)
        and _normalized_key(item.get("instrument_key") or item.get("key"))
    }
    quotes_by_key = {
        key: quote
        for raw_key, quote in live_quotes.items()
        if (key := _normalized_key(raw_key)) is not None
    }
    histories_by_key = {
        key: history
        for raw_key, history in history_by_instrument.items()
        if (key := _normalized_key(raw_key)) is not None
    }
    fundamentals_by_symbol = {
        str(symbol).strip().upper(): value
        for symbol, value in (fundamentals_by_symbol or {}).items()
    }

    decisions = []
    for key in keys:
        instrument = universe_by_key.get(key, {})
        symbol = str(
            instrument.get("symbol")
            or instrument.get("trading_symbol")
            or key.rsplit("|", 1)[-1]
        ).strip().upper()
        quote = quotes_by_key.get(key)
        history = histories_by_key.get(key)
        features = compute_22_technical_features(
            history,
            quote,
            min_history_bars=config.min_history_bars,
        )
        fundamental_snapshot = fundamentals_by_symbol.get(symbol)
        if not isinstance(fundamental_snapshot, Mapping):
            fundamental_snapshot = {}
        else:
            fundamental_snapshot = dict(fundamental_snapshot)
        for field in ("sector", "industry"):
            if field not in fundamental_snapshot and instrument.get(field) is not None:
                fundamental_snapshot[field] = instrument[field]
        decision = evaluate_jev_gatekeeper(
            key,
            symbol,
            quote,
            features,
            fundamental_snapshot,
            config,
            market_regime,
        )
        decisions.append(decision)
        if on_progress is not None and (
            len(decisions) % STAGE2_PROGRESS_INTERVAL == 0
            or len(decisions) == len(keys)
        ):
            on_progress(len(decisions), len(keys))
    decisions.sort(key=lambda decision: (-decision.score, decision.instrument_key))
    result = Stage2BatchResult(keys, decisions)
    if session_state is not None:
        session_state["_stage2_gatekeeper_decisions"] = {
            decision.instrument_key: decision for decision in decisions
        }
    return result


def compute_stage2_features(
    stage0_universe: Sequence[Mapping[str, Any]],
    live_quotes: Mapping[str, Mapping[str, Any]],
    history_by_instrument: Mapping[str, pd.DataFrame],
    fundamentals_by_symbol: Mapping[str, Mapping[str, Any]] | None = None,
    prior_metrics: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    config: GatekeeperConfig = GatekeeperConfig(),
    market_regime: Mapping[str, Any] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> pd.DataFrame:
    """Compute one unfiltered feature row per Stage 0 equity listing, locally."""
    sanitized_histories: dict[str, pd.DataFrame] = {}
    for raw_key, history in history_by_instrument.items():
        key = _normalized_key(raw_key)
        if key is None or not isinstance(history, pd.DataFrame):
            continue
        try:
            normalized = _history_frame(history)
        except ValueError:
            continue
        if not normalized.empty:
            sanitized_histories[key] = history
    equity_count = sum(
        isinstance(item, Mapping)
        and str(item.get("segment") or item.get("exchange") or "").strip().upper()
        in {"NSE_EQ", "BSE_EQ", "NSE", "BSE"}
        and str(item.get("instrument_type") or "EQ").strip().upper() == "EQ"
        for item in stage0_universe
    )
    result = run_stage2_batch(
        stage0_universe,
        live_quotes,
        sanitized_histories,
        fundamentals_by_symbol,
        prior_metrics,
        max_instruments=equity_count,
        min_avg_turnover_inr=0.0,
        config=config,
        market_regime=market_regime,
        on_progress=on_progress,
        deduplicate_issuers=False,
    )
    instruments = {
        key: item
        for item in stage0_universe
        if isinstance(item, Mapping)
        and (key := _normalized_key(item.get("instrument_key") or item.get("key")))
    }
    quotes = {
        key: value
        for raw_key, value in live_quotes.items()
        if (key := _normalized_key(raw_key)) is not None
    }
    histories = {
        key: value
        for raw_key, value in history_by_instrument.items()
        if (key := _normalized_key(raw_key)) is not None
    }
    fundamentals = {
        str(symbol).strip().upper(): value
        for symbol, value in (fundamentals_by_symbol or {}).items()
    }
    metrics = {
        key: value
        for raw_key, value in (prior_metrics or {}).items()
        if (key := _normalized_key(raw_key)) is not None
    }
    records: list[dict[str, Any]] = []
    for decision in result.decisions:
        key = decision.instrument_key
        instrument = instruments.get(key, {})
        symbol = str(
            instrument.get("symbol")
            or instrument.get("trading_symbol")
            or decision.symbol
        ).strip().upper()
        quote = quotes.get(key) or {}
        tech = decision.features if isinstance(decision.features, dict) else {}
        fundamental = fundamentals.get(symbol)
        if not isinstance(fundamental, Mapping):
            fundamental = fundamentals.get(symbol.removesuffix(".BO"))
        fundamental = dict(fundamental) if isinstance(fundamental, Mapping) else {}
        sector = (
            fundamental.get("sector")
            or instrument.get("sector")
            or fundamental.get("industry")
        )
        history = histories.get(key)
        history_count = 0
        return_1d_pct = None
        return_1m_pct = None
        return_3m_pct = None
        change_pct = next(
            (
                number
                for field in ("change_pct", "change_percent", "net_change_pct")
                if (number := _finite_number(quote.get(field))) is not None
            ),
            None,
        )
        if change_pct is None:
            last_price = _finite_number(quote.get("last_price"))
            previous_close = _finite_number(quote.get("close"))
            if (
                last_price is not None
                and previous_close is not None
                and previous_close > 0
            ):
                change_pct = (last_price - previous_close) / previous_close * 100
        if change_pct is not None and change_pct != 0:
            return_1d_pct = change_pct
        if isinstance(history, pd.DataFrame):
            normalized_history = _history_frame(history)
            daily_closes = pd.to_numeric(
                normalized_history.get("close", pd.Series(dtype=float)),
                errors="coerce",
            ).dropna()
            if return_1d_pct is None and len(daily_closes) >= 2 and daily_closes.iloc[-2] > 0:
                return_1d_pct = (
                    (daily_closes.iloc[-1] - daily_closes.iloc[-2])
                    / daily_closes.iloc[-2]
                    * 100
                )
            quote_for_candle = quotes.get(key)
            if isinstance(quote_for_candle, Mapping):
                normalized_history = _append_or_update_live_candle(
                    normalized_history.copy(), quote_for_candle
                )
            history_count = len(normalized_history)
            if len(daily_closes) >= 22:
                close_21_bars_ago = _finite_number(
                    daily_closes.iloc[-22]
                )
                current_price = _finite_number(quote.get("last_price"))
                if current_price is None:
                    current_price = _finite_number(daily_closes.iloc[-1])
                if (
                    current_price is not None
                    and close_21_bars_ago is not None
                    and close_21_bars_ago > 0
                ):
                    return_1m_pct = (
                        (current_price - close_21_bars_ago)
                        / close_21_bars_ago
                        * 100
                    )
                    tech["return_1m_pct"] = return_1m_pct
            if len(daily_closes) >= 64:
                close_63_bars_ago = _finite_number(
                    daily_closes.iloc[-64]
                )
                current_price = _finite_number(quote.get("last_price"))
                if current_price is None:
                    current_price = _finite_number(daily_closes.iloc[-1])
                if (
                    current_price is not None
                    and close_63_bars_ago is not None
                    and close_63_bars_ago > 0
                ):
                    return_3m_pct = (
                        (current_price - close_63_bars_ago)
                        / close_63_bars_ago
                        * 100
                    )
                    tech["return_3m_pct"] = return_3m_pct
            if return_1d_pct is not None:
                tech["return_1d_pct"] = return_1d_pct
        passed_indicators = _positive_indicator_count(tech)
        turnover = _finite_number(metrics.get(key, {}).get("avg_20d_turnover")) if isinstance(metrics.get(key), Mapping) else None
        horizon_tag = (
            "SHORT + LONG"
            if decision.pass_short and decision.pass_long
            else "SHORT-TERM"
            if decision.pass_short
            else "LONG-TERM"
            if decision.pass_long
            else "REJECT"
        )
        verdict = map_jev_signal(
            passed_indicators,
            tech.get("rvol_20"),
            horizon_tag,
            decision.passed,
        )
        row_payload = {
            "instrument": dict(instrument),
            "quote": dict(quote),
            "features": dict(tech),
            "decision": {
                "passed": decision.passed,
                "signal_tier": decision.signal_tier,
                "score": decision.score,
                "reject_reasons": list(decision.reject_reasons),
                "investment_classification": dict(
                    decision.investment_classification
                ),
                "pass_short": decision.pass_short,
                "pass_long": decision.pass_long,
                "failed_short": list(decision.failed_short),
                "failed_long": list(decision.failed_long),
                "missing_metrics": list(
                    decision.investment_classification.get("missing_metrics") or []
                ),
                "horizon_tag": horizon_tag,
            },
            "fundamentals": fundamental,
            "history_bars": history_count,
            "return_1d_pct": return_1d_pct,
            "return_1m_pct": return_1m_pct,
            "return_3m_pct": return_3m_pct,
            "fund_grade_label": fundamental_grade_label(
                _fundamental_value(fundamental, "piotroski_f_score"),
                _fundamental_value(fundamental, "altman_z_score"),
            ),
            "gate_why_reason": gate_why_reason(
                {
                    "ltp": quote.get("last_price"),
                    "spread_pct": quote.get("bid_ask_spread_pct"),
                    "volume": quote.get("volume"),
                    "adx_14": tech.get("adx_14"),
                    "choppiness_14": tech.get("choppiness_14"),
                    "piotroski_f": _fundamental_value(
                        fundamental, "piotroski_f_score"
                    ),
                    "altman_z": _fundamental_value(
                        fundamental, "altman_z_score"
                    ),
                    "promoter_pledge_pct": _fundamental_value(
                        fundamental, "promoter_pledge_pct"
                    ),
                    "history_bars": history_count,
                    "is_locked": quote.get("is_circuit_locked"),
                    "positive_checks": passed_indicators,
                    "rel_volume": tech.get("rvol_20"),
                    "horizon_tag": horizon_tag,
                    "return_1d_pct": return_1d_pct,
                    "return_1m_pct": return_1m_pct,
                    "return_3m_pct": return_3m_pct,
                },
                config,
                verdict,
                decision.passed,
            ),
        }
        records.append(
            {
                "instrument_key": key,
                "ticker": symbol,
                "exchange": (
                    "BSE"
                    if str(instrument.get("segment") or "").upper() == "BSE_EQ"
                    else "NSE"
                ),
                "sector": sector,
                "is_fno": instrument.get("is_fno") is True
                or instrument.get("is_fno") == 1,
                "ltp": _finite_number(quote.get("last_price")),
                "change_pct": change_pct,
                "spread_pct": _finite_number(quote.get("bid_ask_spread_pct")),
                "volume": _finite_number(quote.get("volume")),
                "turnover_20d": turnover,
                "adx_14": _finite_number(tech.get("adx_14")),
                "choppiness_14": _finite_number(tech.get("choppiness_14")),
                "piotroski_f": _finite_number(
                    _fundamental_value(fundamental, "piotroski_f_score")
                ),
                "altman_z": _finite_number(
                    _fundamental_value(fundamental, "altman_z_score")
                ),
                "promoter_pledge_pct": _finite_number(
                    _fundamental_value(fundamental, "promoter_pledge_pct")
                ),
                "positive_checks": passed_indicators,
                "rel_volume": _finite_number(tech.get("rvol_20")),
                "horizon_tag": horizon_tag,
                "return_1d_pct": return_1d_pct,
                "return_1m_pct": return_1m_pct,
                "return_3m_pct": return_3m_pct,
                "fund_grade_label": fundamental_grade_label(
                    _fundamental_value(fundamental, "piotroski_f_score"),
                    _fundamental_value(fundamental, "altman_z_score"),
                ),
                "gate_why_reason": row_payload["gate_why_reason"],
                "verdict": verdict,
                "is_locked": quote.get("is_circuit_locked") is True,
                "history_bars": history_count,
                "stage2_passed": bool(decision.passed and decision.features),
                "row_payload": row_payload,
            }
        )
    return pd.DataFrame.from_records(records)


def _positive_indicator_count(features: Mapping[str, Any]) -> int:
    price = _finite_number(features.get("last_price"))
    macd_line = _finite_number(features.get("macd_line"))
    macd_signal = _finite_number(features.get("macd_signal"))
    positives = 0
    for name in (
        "sma_20",
        "sma_50",
        "sma_200",
        "ema_21",
        "macd_line",
        "macd_signal",
        "macd_hist",
        "rsi_14",
        "bb_upper",
        "bb_lower",
        "bb_width_pct",
        "atr_14",
        "atr_percentile",
        "squeeze_alert",
        "adx_14",
        "choppiness_14",
        "mfi_14",
        "vpt",
        "rvol_20",
        "stoch_k",
        "roc_10",
        "dist_52w_high_pct",
    ):
        value = _finite_number(features.get(name))
        if name in {"sma_20", "sma_50", "sma_200", "ema_21", "bb_lower"}:
            passed = price is not None and value is not None and price > value
        elif name == "macd_line":
            passed = (
                macd_line is not None
                and macd_signal is not None
                and macd_line > macd_signal
            )
        elif name == "macd_signal":
            passed = value is not None and value > 0
        elif name in {"macd_hist", "vpt", "roc_10"}:
            passed = value is not None and value > 0
        elif name == "rsi_14":
            passed = value is not None and 50 <= value <= 70
        elif name == "adx_14":
            passed = value is not None and value >= 18
        elif name == "choppiness_14":
            passed = value is not None and value <= 61.8
        elif name == "mfi_14":
            passed = value is not None and value >= 50
        elif name == "rvol_20":
            passed = value is not None and value >= 1
        elif name == "stoch_k":
            passed = value is not None and 20 <= value <= 80
        elif name == "dist_52w_high_pct":
            passed = value is not None and value >= -10
        else:
            passed = False
        positives += int(passed)
    return positives


def score_technical_features(features: Mapping[str, Any] | None) -> float:
    """Return the deterministic trend score independently of Jev rule thresholds."""
    if not isinstance(features, Mapping) or not features:
        return 0.0
    score = 50.0
    last_price = _finite_number(features.get("last_price"))
    sma_50 = _finite_number(features.get("sma_50"))
    sma_200 = _finite_number(features.get("sma_200"))
    macd_hist = _finite_number(features.get("macd_hist"))
    rsi = _finite_number(features.get("rsi_14"))
    relative_volume = _finite_number(features.get("rvol_20"))
    if last_price is not None and sma_50 is not None and last_price > sma_50:
        score += 10.0
    if sma_50 is not None and sma_200 is not None and sma_50 > sma_200:
        score += 10.0
    if macd_hist is not None and macd_hist > 0:
        score += 8.0
    if rsi is not None and 50 <= rsi <= 70:
        score += 8.0
    if features.get("above_vwap") is True:
        score += 7.0
    if relative_volume is not None and relative_volume >= 1.2:
        score += 7.0
    return min(100.0, round(score, 1))


def map_jev_signal(
    positive_checks: Any,
    relative_volume: Any,
    horizon_tag: Any,
    jev_passed: bool,
) -> str:
    """Map the final technical and investment gates to one deterministic signal."""
    try:
        positives = int(positive_checks)
    except (TypeError, ValueError, OverflowError):
        positives = 0
    volume = _finite_number(relative_volume)
    horizon = str(horizon_tag or "").strip().upper()
    if not jev_passed or horizon == "REJECT" or positives < 8:
        return "REJECTED"
    if positives >= 15 or (
        positives >= 14 and volume is not None and volume >= 1.2
        and horizon == "SHORT + LONG"
    ):
        return "STRONG BUY"
    if positives >= 12:
        return "BUY"
    return "WATCH"


def fundamental_grade_label(piotroski_f: Any, altman_z: Any) -> str:
    """Render available fundamental health metrics without treating missing as zero."""
    f_score = _finite_number(piotroski_f)
    z_score = _finite_number(altman_z)
    if f_score is None and z_score is None:
        return "—"
    f_label = "F—" if f_score is None else f"F{f_score:g}"
    z_label = "Z—" if z_score is None else f"Z{z_score:.1f}"
    return f"{f_label} • {z_label}"


def gate_why_reason(
    row: Mapping[str, Any],
    config: GatekeeperConfig,
    verdict: str,
    jev_passed: bool,
) -> str:
    """Return one concise diagnostic for the pre-AI verdict."""

    def number(field: str) -> float | None:
        return _finite_number(row.get(field))

    horizon = str(row.get("horizon_tag") or row.get("investment_tag") or "").upper()
    positives = number("positive_checks")
    if horizon.strip() == "REJECT":
        return "Horizon REJECT"
    if positives is not None and positives < 8:
        return f"Tech < {int(positives)}/22"

    price = number("ltp")
    if config.enable_min_last_price and (price is None or price < config.min_last_price):
        return f"Price < ₹{config.min_last_price:g}"

    spread = number("spread_pct")
    if config.enable_max_spread_pct and not bool(row.get("spread_gate_skipped")):
        if spread is None or spread < 0:
            return "Spread unavailable"
        if spread > config.max_spread_pct:
            return f"Wide Spread ({spread:.2f}%)"

    volume = number("volume")
    if config.enable_min_daily_volume and (
        volume is None or volume < config.min_daily_volume
    ):
        return "Low Volume"

    f_score = number("piotroski_f")
    if (
        config.enable_min_piotroski_score
        and f_score is not None
        and f_score < config.min_piotroski_score
    ):
        return f"Weak Fund. (F{f_score:g})"

    z_score = number("altman_z")
    if (
        config.enable_min_altman_z_score
        and z_score is not None
        and z_score < config.min_altman_z_score
    ):
        return f"Weak Fund. (Z{z_score:.1f})"

    pledge = number("promoter_pledge_pct")
    if (
        config.enable_max_promoter_pledge_pct
        and pledge is not None
        and pledge > config.max_promoter_pledge_pct
    ):
        return f"High Pledge ({pledge:.1f}%)"

    adx = number("adx_14")
    if config.enable_min_adx_trend and (adx is None or adx < config.min_adx_trend):
        return f"ADX < {config.min_adx_trend:g}"
    choppiness = number("choppiness_14")
    if config.enable_max_choppiness_index and (
        choppiness is None or choppiness > config.max_choppiness_index
    ):
        shown = "—" if choppiness is None else f"{choppiness:.1f}"
        return f"High Chop ({shown})"
    history = number("history_bars")
    if history is None or history < config.min_history_bars:
        return f"History < {config.min_history_bars} bars"
    if row.get("is_locked") is True or str(row.get("is_locked")).lower() in {
        "1",
        "true",
        "yes",
    }:
        return "Circuit Locked"

    rel_volume = number("rel_volume")
    if (
        verdict == "BUY"
        and positives is not None
        and positives >= 14
        and horizon.strip() == "SHORT + LONG"
        and (rel_volume is None or rel_volume < 1.2)
    ):
        return (
            "Low Rel Vol (—)"
            if rel_volume is None
            else f"Low Rel Vol ({rel_volume:.2f}x)"
        )
    if jev_passed:
        return "All Gates Passed"
    return "Gate Failed"


def jev_gate_failure_reasons(
    row: Mapping[str, Any],
    config: GatekeeperConfig,
    *,
    spread_gate_skipped: bool = False,
) -> list[str]:
    """Explain failed enabled rules in user-facing language."""
    reasons: list[str] = []

    def number(name: str) -> float | None:
        return _finite_number(row.get(name))

    price = number("ltp")
    if config.enable_min_last_price and (price is None or price < config.min_last_price):
        reasons.append(f"Last price below Rs {config.min_last_price:g}")

    spread = number("spread_pct")
    if config.enable_max_spread_pct and not spread_gate_skipped:
        if spread is None or spread < 0:
            reasons.append("Bid-ask spread is unavailable")
        elif spread > config.max_spread_pct:
            reasons.append(
                f"Bid-ask spread {spread:.2f}% above {config.max_spread_pct:g}%"
            )

    volume = number("volume")
    if config.enable_min_daily_volume and (
        volume is None or volume < config.min_daily_volume
    ):
        shown = "unavailable" if volume is None else f"{volume:,.0f}"
        reasons.append(
            f"Daily volume {shown} below {config.min_daily_volume:,.0f}"
        )

    adx = number("adx_14")
    if config.enable_min_adx_trend and (
        adx is None or adx < config.min_adx_trend
    ):
        shown = "unavailable" if adx is None else f"{adx:g}"
        reasons.append(f"ADX {shown} below {config.min_adx_trend:g}")

    choppiness = number("choppiness_14")
    if config.enable_max_choppiness_index and (
        choppiness is None or choppiness > config.max_choppiness_index
    ):
        shown = "unavailable" if choppiness is None else f"{choppiness:g}"
        reasons.append(
            f"Choppiness {shown} above {config.max_choppiness_index:g}"
        )

    for enabled, field_name, threshold, comparison, label in (
        (
            config.enable_min_piotroski_score,
            "piotroski_f",
            config.min_piotroski_score,
            "below",
            "Piotroski score",
        ),
        (
            config.enable_min_altman_z_score,
            "altman_z",
            config.min_altman_z_score,
            "below",
            "Altman Z-score",
        ),
        (
            config.enable_max_promoter_pledge_pct,
            "promoter_pledge_pct",
            config.max_promoter_pledge_pct,
            "above",
            "Promoter pledge",
        ),
    ):
        value = number(field_name)
        if not enabled or value is None:
            continue
        failed = value < threshold if comparison == "below" else value > threshold
        if failed:
            suffix = "%" if field_name == "promoter_pledge_pct" else ""
            reasons.append(f"{label} {value:g}{suffix} {comparison} {threshold:g}{suffix}")

    history_bars = number("history_bars")
    if history_bars is None or history_bars < config.min_history_bars:
        shown = "unavailable" if history_bars is None else f"{history_bars:g}"
        reasons.append(
            f"History {shown} bars below {config.min_history_bars} required"
        )
    locked = row.get("is_locked")
    if isinstance(locked, str):
        locked = locked.strip().lower() in {"1", "true", "yes"}
    elif not isinstance(locked, (bool, np.bool_)):
        locked = _finite_number(locked) == 1
    if bool(locked):
        reasons.append("Circuit-locked listing")
    horizon = str(row.get("horizon_tag") or row.get("investment_tag") or "").strip()
    if horizon.upper() == "REJECT":
        reasons.append(
            "Horizon REJECT: fundamental checks did not meet either investment horizon"
        )
    return reasons


def apply_jev_gatekeeper_rules(
    features_df: pd.DataFrame,
    jev_config: Mapping[str, Any],
    published_at_ist: Any = None,
) -> pd.DataFrame:
    """Apply editable scanner thresholds to precomputed columns without I/O."""
    if features_df.empty:
        return features_df.copy()
    defaults = GatekeeperConfig()
    config = {
        name: jev_config.get(name, getattr(defaults, name))
        for name in GatekeeperConfig.__dataclass_fields__
    }
    validated = GatekeeperConfig(**config)
    config = {
        name: getattr(validated, name)
        for name in GatekeeperConfig.__dataclass_fields__
    }
    if int(config["min_history_bars"]) < 50:
        raise ValueError("At least 50 history bars are required.")

    def numeric(name: str) -> np.ndarray:
        if name not in features_df:
            return np.full(len(features_df), np.nan, dtype=float)
        return pd.to_numeric(features_df[name], errors="coerce").to_numpy(
            dtype=float, na_value=np.nan
        )

    ltp = numeric("ltp")
    mask = np.isfinite(ltp) & (ltp >= float(config["min_last_price"]))
    if not config["enable_min_last_price"]:
        mask = np.isfinite(ltp) & (ltp > 0)
    enabled_rules = (
        ("enable_max_spread_pct", "spread_pct", "le", "max_spread_pct"),
        ("enable_min_daily_volume", "volume", "ge", "min_daily_volume"),
        ("enable_min_adx_trend", "adx_14", "ge", "min_adx_trend"),
        (
            "enable_max_choppiness_index",
            "choppiness_14",
            "le",
            "max_choppiness_index",
        ),
        ("enable_min_piotroski_score", "piotroski_f", "ge", "min_piotroski_score"),
        ("enable_min_altman_z_score", "altman_z", "ge", "min_altman_z_score"),
        (
            "enable_max_promoter_pledge_pct",
            "promoter_pledge_pct",
            "le",
            "max_promoter_pledge_pct",
        ),
    )
    skip_spread_gate = should_skip_off_market_spread_gate(
        features_df, published_at_ist
    )
    for enabled, column, operation, threshold in enabled_rules:
        if not config[enabled]:
            continue
        if column == "spread_pct" and skip_spread_gate:
            continue
        values = numeric(column)
        known = np.isfinite(values)
        threshold_value = float(config[threshold])
        comparison = (
            values <= threshold_value if operation == "le" else values >= threshold_value
        )
        if column == "spread_pct":
            comparison &= values >= 0
        if column in {"piotroski_f", "altman_z", "promoter_pledge_pct"}:
            # Unknown fundamentals remain unknown and do not become zero-valued failures.
            mask &= ~known | comparison
        else:
            mask &= known & comparison
    for horizon_column in ("horizon_tag", "investment_tag"):
        if horizon_column in features_df:
            mask &= ~features_df[horizon_column].astype(str).str.strip().str.upper().eq(
                "REJECT"
            ).to_numpy()
    if "positive_checks" in features_df:
        positive = pd.to_numeric(features_df["positive_checks"], errors="coerce")
        mask &= positive.ge(8).fillna(False).to_numpy()
    history = numeric("history_bars")
    mask &= np.isfinite(history) & (history >= int(config["min_history_bars"]))
    if "is_locked" in features_df:
        locked = features_df["is_locked"].map(
            lambda value: (
                value
                if isinstance(value, (bool, np.bool_))
                else str(value).strip().lower() in {"1", "true", "yes"}
            )
        ).to_numpy(dtype=bool)
        mask &= ~locked
    result = features_df.loc[mask].copy()
    result.attrs["spread_gate_skipped"] = skip_spread_gate
    if not result.empty and "positive_checks" in result:
        positive = (
            pd.to_numeric(result["positive_checks"], errors="coerce")
            .fillna(0)
        )
        relative_volume = next(
            (
                result[name]
                for name in ("rel_volume", "rvol_20", "Volume_vs_average")
                if name in result
            ),
            pd.Series(np.nan, index=result.index),
        )
        horizon = next(
            (
                result[name]
                for name in ("horizon_tag", "investment_tag")
                if name in result
            ),
            pd.Series("", index=result.index),
        )
        result["verdict"] = [
            map_jev_signal(count, volume, tag, True)
            for count, volume, tag in zip(
                positive, relative_volume, horizon
            )
        ]
        result["signal"] = result["verdict"]
        result["fund_grade_label"] = [
            fundamental_grade_label(f_score, z_score)
            for f_score, z_score in zip(
                result.get("piotroski_f", pd.Series(None, index=result.index)),
                result.get("altman_z", pd.Series(None, index=result.index)),
            )
        ]
        result["spread_gate_skipped"] = skip_spread_gate
        result["gate_why_reason"] = [
            gate_why_reason(
                row,
                validated,
                verdict,
                True,
            )
            for row, verdict in zip(
                result.to_dict(orient="records"), result["verdict"]
            )
        ]
    return result


def should_skip_off_market_spread_gate(
    features_df: pd.DataFrame, published_at_ist: Any
) -> bool:
    """Skip the spread gate when depth is absent across at least 95% of rows."""
    if not len(features_df):
        return False
    spreads = (
        pd.to_numeric(features_df["spread_pct"], errors="coerce")
        if "spread_pct" in features_df
        else pd.Series(np.nan, index=features_df.index)
    )
    unusable_ratio = float((~np.isfinite(spreads) | spreads.lt(0)).mean())
    return unusable_ratio >= 0.95
