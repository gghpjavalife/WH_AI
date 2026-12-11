"""Technical, fundamental, and news research for portfolio stock holdings."""

from __future__ import annotations

import math
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import streamlit as st

from features.equities.market_data import (
    MarketDataError,
    assess_stock,
    calculate_indicators,
    fetch_daily_history,
)
from .fundamentals import FundamentalsDataError, fetch_company_fundamentals
from .news import CompanyNewsError, fetch_company_news
from .stock_context import (
    CONTEXT_TTL,
    append_context_to_row,
    holding_identity,
    load_holding_context,
)
from core.config import configured_value
from core.logging import log_failure
from services.home_holdings_cache import (
    apply_live_jev_gatekeeper,
    holding_cache_key,
)
from features.home.equity_portfolio import holding_research_metrics

_HOLDINGS_EXECUTOR = ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="holdings-research"
)
_IST = ZoneInfo("Asia/Kolkata")


def _cancel_holding_jobs() -> None:
    jobs = st.session_state.pop("holding_research_jobs", {})
    for future in jobs.values():
        future.cancel()


def _collect_holding_jobs() -> None:
    jobs = st.session_state.setdefault("holding_research_jobs", {})
    context_cache = st.session_state.setdefault("stock_context_cache", {})
    research_cache = st.session_state.setdefault("stock_research_cache", {})
    for job_key, future in list(jobs.items()):
        if not future.done():
            continue
        del jobs[job_key]
        kind, key = job_key
        try:
            result = future.result()
        except (requests.RequestException, ValueError, TypeError, RuntimeError,
                OSError, KeyError, IndexError) as error:
            message = log_failure(f"Holding {kind} for {key}", error)
            result = {"error": message} if kind == "context" else {
                "signal": "Not rated", "reason": "Research unavailable.",
                "errors": {"research": message},
            }
        if kind == "context":
            context_cache[key] = (datetime.now(timezone.utc), result)
        else:
            research_cache[f"selected_stock_research_{key}"] = result


@st.fragment(run_every=2)
def _watch_holding_jobs() -> None:
    jobs = st.session_state.get("holding_research_jobs", {})
    if jobs and any(future.done() for future in jobs.values()):
        st.rerun(scope="app")

_FUNDAMENTAL_RULES = (
    ("trailingPE", "Trailing P/E", lambda value: 1 if 0 < value <= 25 else -1 if value <= 0 or value > 40 else 0),
    ("forwardPE", "Forward P/E", lambda value: 1 if 0 < value <= 25 else -1 if value <= 0 or value > 40 else 0),
    ("priceToBook", "Price / book", lambda value: 1 if 0 < value <= 3 else -1 if value >= 8 else 0),
    ("pegRatio", "PEG ratio", lambda value: 1 if 0 < value <= 1.5 else -1 if value >= 3 else 0),
    ("returnOnEquity", "Return on equity", lambda value: 1 if value >= 0.15 else -1 if value < 0.05 else 0),
    ("profitMargins", "Profit margin", lambda value: 1 if value > 0.10 else -1 if value <= 0 else 0),
    ("revenueGrowth", "Revenue growth", lambda value: 1 if value > 0 else -1 if value < 0 else 0),
    ("earningsGrowth", "Earnings growth", lambda value: 1 if value > 0 else -1 if value < 0 else 0),
    ("debtToEquity", "Debt / equity", lambda value: 1 if value <= 100 else -1 if value >= 200 else 0),
    ("freeCashflow", "Free cash flow", lambda value: 1 if value > 0 else -1 if value < 0 else 0),
)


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


def _listed_company_names(master: pd.DataFrame) -> dict[tuple[str, str], str]:
    companies = {}
    for listing in master.itertuples(index=False):
        symbol = str(getattr(listing, "Symbol", "")).strip().upper()
        exchange = str(getattr(listing, "Exchange", "")).strip().upper()
        company = str(getattr(listing, "Company", "")).strip()
        if not symbol or not company or exchange not in {"NSE", "BSE"}:
            continue
        companies[(symbol.removesuffix(".BO"), exchange)] = company
        ticker = str(getattr(listing, "Ticker", "")).strip().upper()
        if ticker:
            companies[(ticker, exchange)] = company
    return companies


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


def _fundamental_component(
    fundamentals: dict[str, Any] | None,
) -> tuple[float | None, list[dict[str, object]]]:
    if not fundamentals:
        return None, []
    values = fundamentals.get("values")
    if not isinstance(values, dict):
        return None, []
    scored: list[dict[str, object]] = []
    for key, label, rule in _FUNDAMENTAL_RULES:
        value = values.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        score = rule(float(value))
        scored.append(
            {
                "Fundamental": label,
                "Value": value,
                "Assessment": (
                    "Positive" if score > 0 else "Negative" if score < 0 else "Neutral"
                ),
                "Score": score,
            }
        )
    if len(scored) < 3:
        return None, scored
    return (
        sum(int(metric["Score"]) for metric in scored) / len(scored),
        scored,
    )


def combine_stock_signal(
    technical: dict[str, Any] | None,
    fundamentals: dict[str, Any] | None,
    news: dict[str, Any] | None,
) -> dict[str, Any]:
    """Blend available technical, fundamental, and headline evidence."""
    components: list[tuple[str, float, float]] = []
    if technical:
        evaluated = int(technical.get("evaluated_checks", 0))
        bullish = int(technical.get("bullish_checks", 0))
        bearish = int(technical.get("bearish_checks", 0))
        if evaluated >= 10:
            components.append(
                ("Technical", (bullish - bearish) / evaluated, 0.5)
            )

    fundamental_score, fundamental_checks = _fundamental_component(fundamentals)
    if fundamental_score is not None:
        components.append(("Fundamentals", fundamental_score, 0.3))

    articles = news.get("headlines", []) if news else []
    scored_news = [
        int(article["sentiment"])
        for article in articles
        if isinstance(article, dict) and article.get("sentiment") in {-1, 0, 1}
    ]
    if scored_news:
        components.append(
            ("News headlines", sum(scored_news) / len(scored_news), 0.2)
        )

    if not components:
        return {
            "signal": "Not rated",
            "score": None,
            "reason": (
                "Not enough technical checks, company fundamentals, or recent "
                "headlines are available to calculate a signal."
            ),
            "fundamental_checks": fundamental_checks,
        }

    total_weight = sum(weight for _, _, weight in components)
    score = sum(value * weight for _, value, weight in components) / total_weight
    if score >= 0.6:
        signal = "Strong Buy"
    elif score >= 0.2:
        signal = "Buy"
    elif score <= -0.6:
        signal = "Strong Sell"
    elif score <= -0.2:
        signal = "Sell"
    else:
        signal = "Hold"
    evidence = ", ".join(
        f"{name} {value:+.2f}" for name, value, _ in components
    )
    return {
        "signal": signal,
        "score": score,
        "reason": f"{signal} · combined evidence score {score:+.2f} ({evidence}).",
        "fundamental_checks": fundamental_checks,
    }


def _analyze_selected_stock(ticker: str) -> dict[str, Any]:
    technical = None
    fundamentals = None
    news = None
    errors: dict[str, str] = {}
    try:
        indicators = calculate_indicators(fetch_daily_history(ticker))
        technical = assess_stock(indicators)
        technical["raw_indicators"] = indicators
    except (MarketDataError, requests.RequestException, ValueError) as error:
        errors["technical"] = str(error)
    try:
        fundamentals = fetch_company_fundamentals(ticker)
    except FundamentalsDataError as error:
        errors["fundamentals"] = str(error)
    try:
        news = fetch_company_news(ticker)
    except CompanyNewsError as error:
        errors["news"] = str(error)
    combined = combine_stock_signal(technical, fundamentals, news)
    return {
        **combined,
        "technical": technical,
        "fundamentals": fundamentals,
        "news": news,
        "errors": errors,
    }


def _build_holding_scan_row(
    holding: pd.Series,
    research: dict[str, Any],
    *,
    company_name: str | None = None,
) -> tuple[dict[str, object], dict[str, object]]:
    from features.equities.scanner import build_scan_table_payload

    ticker = _ticker_value(holding.get("Ticker"))
    company = _text(company_name, _text(holding.get("Company"), ticker))
    instrument_key = _text(holding.get("Instrument_Key")).upper()
    exchange = (
        "BSE" if instrument_key.startswith("BSE_EQ|") or ticker.endswith(".BO")
        else "NSE"
    )
    suffix = ".BO" if exchange == "BSE" else ".NS"
    qualified_ticker = ticker if ticker.endswith(suffix) else ticker.removesuffix(".NS").removesuffix(".BO") + suffix
    technical = research.get("technical")
    indicators = (
        technical.get("raw_indicators", {}) if isinstance(technical, dict) else {}
    )
    assessment = technical or {}
    market_keys = {
        "SMA_20": "sma20",
        "SMA_50": "sma50",
        "SMA_200": "sma200",
        "EMA_12": "ema12",
        "EMA_26": "ema26",
        "RSI_14": "rsi14",
        "MACD": "macd",
        "MACD_signal": "macd_signal",
        "MACD_histogram": "macd_histogram",
        "ATR_14": "atr14",
        "ATR_%": "atr_pct",
        "ADX_14": "adx14",
        "Plus_DI_14": "plus_di14",
        "Minus_DI_14": "minus_di14",
        "CCI_20": "cci20",
        "MFI_14": "mfi14",
        "OBV_change_20d": "obv_change20",
        "Bollinger_lower": "bollinger_lower",
        "Bollinger_middle": "bollinger_middle",
        "Bollinger_upper": "bollinger_upper",
        "Bollinger_width_%": "bollinger_width_pct",
        "Stochastic_%K": "stochastic_k",
        "Stochastic_%D": "stochastic_d",
        "Volatility_20d_annualized_%": "volatility20_annualized_pct",
        "Return_1m_%": "return_1m_pct",
        "Return_3m_%": "return_3m_pct",
        "Average_volume_20d": "average_volume_20",
        "Volume_vs_average": "relative_volume",
        "52w_high": "high_52w",
        "52w_low": "low_52w",
        "52w_range_position_%": "price_52w_position_pct",
        "Daily_change_%": "daily_change_pct",
        "Price": "price",
    }
    scanner_row: dict[str, object] = {
        key: indicators.get(source)
        for key, source in market_keys.items()
        if source in indicators
    }
    positive_count = assessment.get("bullish_checks")
    try:
        positive_count = int(positive_count) if positive_count is not None else None
    except (TypeError, ValueError, OverflowError):
        positive_count = None
    evaluated_count = assessment.get("evaluated_checks")
    try:
        evaluated_count = int(evaluated_count) if evaluated_count is not None else None
    except (TypeError, ValueError, OverflowError):
        evaluated_count = None
    scanner_row.update(
        {
            "Ticker": qualified_ticker,
            "Price": _number(holding.get("LTP")),
            "Recommendation": str(research.get("signal", "Not rated")).upper(),
            "Signal_score": _number(research.get("score")),
            "Positive_signals": positive_count,
            "Total_signals": evaluated_count,
            "Reason": str(research.get("reason", "No research is available.")),
            "Indicator_checks": [
                (
                    item.get("Indicator", ""),
                    item.get("Value", ""),
                    item.get("Signal", "Neutral"),
                )
                for item in assessment.get("indicators", [])
                if isinstance(item, dict)
            ],
        }
    )
    payload, config = build_scan_table_payload(
        [scanner_row],
        {
            qualified_ticker:
                f"{qualified_ticker.removesuffix('.NS').removesuffix('.BO')} · "
                f"{company} ({exchange})"
        },
    )
    item = payload[0]
    market_value = holding.get("Market_Value", holding.get("Gross_Exposure"))
    item.update(
        {
            "ticker": qualified_ticker,
            "displayTicker": qualified_ticker,
            "quantity": _number(holding.get("Qty")),
            "average": _number(holding.get("Avg_Price")),
            "investment": _number(holding.get("Investment")),
            "holdingValue": _number(market_value),
            "pnl": _number(holding.get("P&L")),
            "returnPct": _number(holding.get("Returns_%")),
            "allocationPct": _number(holding.get("Allocation_%")),
            "extraGroups": [
                [
                    "Holding details",
                    [
                        ["holding_quantity", "Quantity"],
                        ["holding_average", "Average cost"],
                        ["holding_value", "Market value"],
                        ["holding_pnl", "P&L"],
                        ["holding_return", "Return"],
                        ["holding_allocation", "Portfolio share"],
                    ],
                ]
            ],
            "extraSections": [],
        }
    )
    holding_values = {
        "holding_quantity": f"{_number(holding.get('Qty')):,.2f}",
        "holding_average": f"₹{_number(holding.get('Avg_Price')):,.2f}",
        "holding_value": f"₹{_number(market_value):,.2f}",
        "holding_pnl": f"₹{_number(holding.get('P&L')):,.2f}",
        "holding_return": f"{_number(holding.get('Returns_%')):+.2f}%",
        "holding_allocation": f"{_number(holding.get('Allocation_%')):.2f}%",
    }
    holding_tones = {
        "holding_quantity": "neu",
        "holding_average": "neu",
        "holding_value": "neu",
        "holding_pnl": "pos" if _number(holding.get("P&L")) >= 0 else "neg",
        "holding_return": "pos" if _number(holding.get("Returns_%")) >= 0 else "neg",
        "holding_allocation": "neu",
    }
    item["ind"].update(
        {
            key: [value, holding_tones[key]]
            for key, value in holding_values.items()
        }
    )
    if pd.isna(holding.get("Allocation_%")):
        item["ind"]["holding_allocation"] = ["Unavailable", "unknown"]
    fundamental_checks = {
        str(check.get("Fundamental")): str(check.get("Assessment", "Neutral")).lower()
        for check in research.get("fundamental_checks", [])
        if isinstance(check, dict)
    }
    fundamentals = research.get("fundamentals")
    if isinstance(fundamentals, dict):
        fundamental_items = []
        for index, metric in enumerate(fundamentals.get("metrics", [])):
            if not isinstance(metric, dict):
                continue
            label = str(metric.get("Fundamental", "Fundamental"))
            key = f"fundamental_{index}"
            assessment_name = fundamental_checks.get(label, "neutral")
            tone = "pos" if assessment_name == "positive" else "neg" if assessment_name == "negative" else "neu"
            item["ind"][key] = [str(metric.get("Value", "—")), tone]
            fundamental_items.append([key, label])
        if fundamental_items:
            item["extraGroups"].append(["Fundamentals", fundamental_items])
            item["extraSections"].append(
                {
                    "title": "Fundamental screen",
                    "note": (
                        f"{fundamentals.get('available_count', 0)} of "
                        f"{fundamentals.get('expected_count', 0)} company metrics "
                        f"available from {fundamentals.get('source', 'public data')}. "
                        "Assessments use general screening heuristics, not "
                        "sector-adjusted valuation rules."
                    ),
                }
            )
    availability = {}
    if not isinstance(fundamentals, dict) and research.get("errors", {}).get("fundamentals"):
        availability["fundamentals"] = f"Fundamentals: {research['errors']['fundamentals']}"

    news = research.get("news")
    if isinstance(news, dict):
        headlines = []
        for article in news.get("headlines", []):
            if not isinstance(article, dict):
                continue
            sentiment = article.get("sentiment")
            headlines.append(
                {
                    "title": str(article.get("title", "")),
                    "url": str(article.get("url", "")),
                    "publisher": str(article.get("publisher", "")),
                    "published": str(article.get("published", "")),
                    "sentiment": sentiment if sentiment in (-1, 0, 1) else None,
                    "sentimentLabel": {
                        1: "Positive terms",
                        0: "Neutral / mixed",
                        -1: "Negative terms",
                    }.get(sentiment, "Neutral / mixed"),
                }
            )
        if headlines:
            item["extraSections"].append(
                {
                    "title": "Recent company headlines",
                    "note": (
                        f"Source: {news.get('source', 'Public headlines')}. "
                        "Headline sentiment is a keyword-only context signal."
                    ),
                    "items": headlines,
                }
            )
    elif research.get("errors", {}).get("news"):
        availability["news"] = f"News: {research['errors']['news']}"
    if availability:
        item["extraSections"].append({
            "title": "Data availability", "note": " ".join(availability.values()),
            "availability": availability,
        })

    if research.get("errors", {}).get("technical"):
        item["extraSections"].insert(
            0,
            {
                "title": "Technical indicators",
                "note": str(research["errors"]["technical"]),
            },
        )

    config["signals"] = [
        "STRONG BUY",
        "BUY",
        "HOLD",
        "SELL",
        "STRONG SELL",
        "NOT RATED",
    ]
    config["showFilters"] = False
    config["exportColumns"] = [
        ["label", "Stock"],
        ["ticker", "Ticker"],
        ["signal", "Signal"],
        ["score", "Signal score"],
        ["price", "Price"],
        ["chg", "Day change %"],
        ["m1", "1 month %"],
        ["rsi", "RSI 14"],
        ["vol", "Volume vs average"],
        ["quantity", "Quantity"],
        ["average", "Average cost"],
        ["holdingValue", "Market value"],
        ["pnl", "P&L"],
        ["returnPct", "Return %"],
        ["allocationPct", "Portfolio share %"],
        ["reason", "Signal reason"],
    ]
    return item, config


def _scanner_feature_research(feature_row: dict[str, Any]) -> dict[str, Any]:
    result = apply_live_jev_gatekeeper(feature_row)
    payload = feature_row.get("row_payload")
    payload = payload if isinstance(payload, dict) else {}
    features = payload.get("features")
    features = features if isinstance(features, dict) else {}
    technical_keys = {
        "sma20": "sma_20",
        "sma50": "sma_50",
        "sma200": "sma_200",
        "rsi14": "rsi_14",
        "macd": "macd_line",
        "macd_signal": "macd_signal",
        "macd_histogram": "macd_hist",
        "atr14": "atr_14",
        "atr_pct": "atr_percentile",
        "adx14": "adx_14",
        "mfi14": "mfi_14",
        "bollinger_lower": "bb_lower",
        "bollinger_middle": "bb_middle",
        "bollinger_upper": "bb_upper",
        "bollinger_width_pct": "bb_width_pct",
        "stochastic_k": "stoch_k",
        "relative_volume": "rvol_20",
    }
    raw_indicators = {
        target: features[source]
        for target, source in technical_keys.items()
        if source in features
    }
    positive_checks = feature_row.get("positive_checks")
    try:
        positive_checks = int(positive_checks)
    except (TypeError, ValueError, OverflowError):
        positive_checks = None
    signal = {
        "STRONG_BUY": "Strong Buy",
        "BUY": "Buy",
        "WATCH": "Hold",
        "REJECTED": "Rejected",
    }.get(str(result.get("signal_tier") or "").upper(), "Not rated")
    reasons = result.get("reject_reasons") or []
    reason = (
        "Jev Gatekeeper passed using the current cached scanner snapshot."
        if result["passed"]
        else "Jev Gatekeeper: " + ", ".join(str(item) for item in reasons)
        if result["passed"] is False and reasons
        else "Jev Gatekeeper did not pass; no rejection details were published."
        if result["passed"] is False
        else "Jev Gatekeeper decision is unavailable in the cached scanner row."
    )
    classification = result.get("investment_classification") or {}
    if not isinstance(classification, dict):
        classification = {}
    decision = payload.get("decision")
    decision = decision if isinstance(decision, dict) else {}
    classification = {
        **classification,
        **{
            name: decision[name]
            for name in (
                "pass_short",
                "pass_long",
                "failed_short",
                "failed_long",
                "missing_metrics",
            )
            if name in decision
        },
    }
    return {
        "signal": signal,
        "score": result.get("score"),
        "reason": reason,
        "technical": {
            "raw_indicators": raw_indicators,
            "bullish_checks": positive_checks,
            "evaluated_checks": 22,
            "indicators": [],
        },
        "scanner": {
            **result,
            "investment_classification": classification,
            "batch_id": feature_row.get("batch_id"),
        },
    }


def _append_scanner_feature_details(
    row: dict[str, Any],
    feature_row: dict[str, Any],
    research: dict[str, Any],
    published_at_ist: str | None = None,
) -> None:
    scanner = research.get("scanner")
    if not isinstance(scanner, dict):
        return
    indicator = row.setdefault("ind", {})
    groups = row.setdefault("extraGroups", [])
    details: list[tuple[str, Any]] = [
        (
            "Jev Gatekeeper",
            "Passed"
            if scanner.get("passed") is True
            else "Did not pass"
            if scanner.get("passed") is False
            else "Not available",
        ),
        ("Investment horizon", scanner.get("horizon_tag")),
        ("Positive technical checks", (
            f"{scanner['positive_checks']}/22"
            if scanner.get("positive_checks") is not None
            else None
        )),
        ("Scanner snapshot", published_at_ist),
        ("Feature row updated", feature_row.get("updated_at")),
    ]
    enrichment = feature_row.get("stage3_enrichment")
    if isinstance(enrichment, dict):
        try:
            fetched_at = float(enrichment.get("fetched_at"))
            details.append(
                (
                    "Enrichment updated",
                    datetime.fromtimestamp(fetched_at, timezone.utc)
                    .astimezone(_IST)
                    .strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                    + "+05:30",
                )
            )
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    for index, (label, value) in enumerate(details):
        if value is None:
            continue
        key = f"scanner_signal_{index}"
        indicator[key] = [str(value), "neu"]
    groups.append(
        [
            "Cached scanner signal",
            [
                [f"scanner_signal_{index}", label]
                for index, (label, value) in enumerate(details)
                if value is not None
            ],
        ]
    )

    feature_values = scanner.get("features")
    feature_values = feature_values if isinstance(feature_values, dict) else {}
    if feature_values:
        technical_items = []
        for index, (name, value) in enumerate(feature_values.items()):
            key = f"scanner_indicator_{index}"
            rendered = (
                "Unavailable"
                if value is None
                else "Yes"
                if value is True
                else "No"
                if value is False
                else str(value)
            )
            tone = "unknown" if value is None else "neu"
            indicator[key] = [rendered, tone]
            technical_items.append([key, name.replace("_", " ").title()])
        if technical_items:
            groups.append(["Cached daily technical indicators", technical_items])

    classification = scanner.get("investment_classification")
    classification = classification if isinstance(classification, dict) else {}
    rule_items = []
    for field, label in (
        ("pass_short", "Short-term classification"),
        ("pass_long", "Long-term classification"),
        ("failed_short", "Short-term checks not met"),
        ("failed_long", "Long-term checks not met"),
        ("missing_metrics", "Unavailable fundamentals"),
    ):
        value = classification.get(field)
        if value is None or value == []:
            continue
        key = f"scanner_rule_{len(rule_items)}"
        rendered = "Yes" if value is True else "No" if value is False else ", ".join(
            str(item) for item in value
        ) if isinstance(value, list) else str(value)
        indicator[key] = [rendered, "neu"]
        rule_items.append([key, label])
    reject_reasons = scanner.get("reject_reasons")
    if isinstance(reject_reasons, list) and reject_reasons:
        key = f"scanner_rule_{len(rule_items)}"
        indicator[key] = [", ".join(str(item) for item in reject_reasons), "neu"]
        rule_items.append([key, "Current Jev rule results"])
    if rule_items:
        groups.append(["Jev rule breakdown", rule_items])

    if not isinstance(enrichment, dict):
        key = "scanner_enrichment_status"
        indicator[key] = ["Not cached", "unknown"]
        groups.append(["Cached Stage 3 enrichment", [[key, "Availability"]]])
        return
    indicator["scanner_enrichment_status"] = ["Cached", "pos"]
    enrichment_items = [["scanner_enrichment_status", "Availability"]]
    for section, section_data in enrichment.items():
        if not isinstance(section_data, dict):
            continue
        for name, value in section_data.items():
            if value is None or isinstance(value, dict):
                continue
            if isinstance(value, list):
                if name in {"recent_headlines", "headlines"}:
                    for article in value[:5]:
                        if not isinstance(article, dict) or not article.get("title"):
                            continue
                        key = f"scanner_enrichment_{len(enrichment_items)}"
                        indicator[key] = [str(article["title"]), "neu"]
                        enrichment_items.append(
                            [
                                key,
                                f"{section.replace('_', ' ').title()} · "
                                f"{name.replace('_', ' ').title()}",
                            ]
                        )
                continue
            key = f"scanner_enrichment_{len(enrichment_items)}"
            indicator[key] = [str(value), "neu"]
            enrichment_items.append(
                [key, f"{section.replace('_', ' ').title()} · {name.replace('_', ' ').title()}"]
            )
    if enrichment_items:
        groups.append(["Cached Stage 3 enrichment", enrichment_items])


def _holding_table_columns(layout: str) -> list[list[object]]:
    equity_columns: list[list[object]] = [
        ["ticker", "Ticker", 0],
        ["signal", "Signal", 0],
        ["pnl", "P&L", 1, "currency-change"],
        ["returnPct", "Returns %", 1, "percent"],
        ["quantity", "Qty", 1, "number"],
        ["average", "Avg price", 1, "currency"],
        ["price", "LTP", 1, "currency"],
        ["investment", "Investment", 1, "currency"],
        ["holdingValue", "Market value", 1, "currency"],
        ["allocationPct", "Allocation %", 1, "percent"],
    ]
    trading_columns: list[list[object]] = [
        ["stock", "Stock", 0],
        ["signal", "Signal", 0],
        ["pnl", "Open P&L", 1, "currency-change"],
        ["returnPct", "Return", 1, "percent"],
        ["price", "Price", 1, "currency"],
        ["chg", "Day change", 1, "percent"],
        ["m1", "1 month", 1, "percent"],
        ["rsi", "RSI 14", 1, "number"],
        ["vol", "Volume", 1, "multiplier"],
        ["strength", "Strength", 0],
        ["quantity", "Open quantity", 1, "number"],
        ["average", "Average price", 1, "currency"],
        ["holdingValue", "Gross exposure", 1, "currency"],
    ]
    layouts = {
        "home_equity": equity_columns,
        "equity": equity_columns,
        "trading": trading_columns,
    }
    return layouts.get(layout, equity_columns)


def _home_equity_columns() -> list[list[object]]:
    return [
        ["stock", "TICKER", 0],
        ["signal", "ACTION", 0],
        ["weight_pct", "WEIGHT %", 1, "percent"],
        ["pnl", "P&L", 1, "currency-change"],
        ["returnPct", "RETURN %", 1, "percent"],
        ["chg", "1D %", 1, "percent"],
        ["m1", "1M %", 1, "percent"],
        ["m3", "3M %", 1, "percent"],
        ["price", "LTP", 1, "currency"],
        ["average", "AVG COST", 1, "currency"],
        ["holdingValue", "MKT VALUE", 1, "currency"],
        ["investment_tag", "HORIZON", 0],
        ["strength", "TECH SCORE", 0],
        ["gate_why", "GATE WHY", 0],
        ["ai_review", "AI REVIEW", 0],
    ]


def _set_home_holding_tabs(
    row: dict[str, Any],
    holding: pd.Series,
    feature: dict[str, Any] | None,
    total_portfolio_value: float,
    ai_review: dict[str, Any] | None,
) -> None:
    metrics = holding_research_metrics(
        holding.to_dict(), feature, total_portfolio_value, ai_review
    )
    row.update(
        {
            "signal": metrics["action"],
            "weight_pct": metrics["weight_pct"],
            "pnl": metrics["pnl"],
            "returnPct": metrics["return_pct"],
            "chg": metrics["daily_change_pct"],
            "m1": metrics["return_1m_pct"],
            "m3": metrics["return_3m_pct"],
            "price": metrics["ltp"],
            "average": metrics["avg_cost"],
            "holdingValue": metrics["market_value"],
            "investment": metrics["invested_value"],
            "allocationPct": metrics["weight_pct"],
            "quantity": metrics["qty"],
            "holding_quantity": metrics["qty"],
            "cartSignal": "SELL" if metrics["action"] == "TRIM / EXIT" else "BUY",
            "cartQuantity": (
                -min(
                    abs(metrics["qty"]),
                    max(1, int(abs(metrics["qty"]) * 0.25)),
                )
                if metrics["action"] == "TRIM / EXIT" and metrics["qty"]
                else metrics["qty"]
            ),
            "investment_tag": metrics["horizon"],
            "pos": metrics["positive_checks"],
            "total": 22,
            "gate_why": metrics["gate_why"],
            "ai_review": metrics["ai_review"],
            "is_fno": metrics["is_fno"],
            "ticker": str(row.get("ticker") or "").upper(),
            "stockTicker": _ticker_value(holding.get("Ticker")).removesuffix(".NS")
            .removesuffix(".BO")
            .removesuffix("-EQ"),
        }
    )
    indicator = row.setdefault("ind", {})

    def add_metric(key: str, label: str, value: Any, suffix: str = "") -> str:
        if value is None:
            rendered = "—"
        elif label in {
            "Invested Value",
            "Market Value",
            "Unrealized P&L",
            "ATR Trailing Stop",
        }:
            try:
                rendered = f"₹{float(value):,.2f}"
            except (TypeError, ValueError, OverflowError):
                rendered = str(value)
        elif label in {"Portfolio Weight %", "1D %", "1M %", "3M %"}:
            try:
                rendered = f"{float(value):+.2f}{suffix}"
            except (TypeError, ValueError, OverflowError):
                rendered = f"{value}{suffix}"
        else:
            rendered = f"{value}{suffix}"
        indicator[key] = [rendered, "unknown" if value is None else "neu"]
        return key

    position_keys = [
        add_metric("home_qty", "Qty", metrics["qty"]),
        add_metric("home_invested", "Invested Value", metrics["invested_value"], ""),
        add_metric("home_market_value", "Market Value", metrics["market_value"], ""),
        add_metric("home_weight", "Portfolio Weight %", metrics["weight_pct"], "%"),
        add_metric("home_pnl", "Unrealized P&L", metrics["pnl"], ""),
        add_metric("home_1d", "1D %", metrics["daily_change_pct"], "%"),
        add_metric("home_1m", "1M %", metrics["return_1m_pct"], "%"),
        add_metric("home_3m", "3M %", metrics["return_3m_pct"], "%"),
        add_metric("home_atr_stop", "ATR Trailing Stop", metrics["atr_trailing_stop"], ""),
    ]
    gate_keys = [
        add_metric(
            "home_tech_score",
            "TECH SCORE (X/22)",
            f"{metrics['positive_checks']}/22"
            if metrics["positive_checks"] is not None
            else None,
        ),
        add_metric("home_gate_why", "GATE WHY", metrics["gate_why"]),
    ]
    for index, check in enumerate(metrics["indicator_checks"]):
        key = f"home_indicator_{index}"
        status = str(check.get("status") or "Unavailable")
        tone = "pos" if status == "Positive" else "neg" if status == "Negative" else (
            "unknown" if status == "Unavailable" else "neu"
        )
        indicator[key] = [
            f"{check.get('value', '—')} · {status}",
            tone,
        ]
        gate_keys.append(key)

    fundamentals = metrics["fundamentals"]
    fundamental_values = fundamentals.get("values")
    if isinstance(fundamental_values, dict):
        fundamentals = {**fundamentals, **fundamental_values}
    fundamental_keys = []
    for key, label, aliases, suffix in (
        ("home_piotroski", "Piotroski F-Score", ("piotroski_f", "piotroski_f_score"), ""),
        ("home_altman", "Altman Z-Score", ("altman_z", "altman_z_score"), ""),
        ("home_roe", "ROE", ("roe", "return_on_equity"), "%"),
        ("home_roce", "ROCE", ("roce", "return_on_capital_employed"), "%"),
        ("home_pledge", "Promoter Pledging %", ("promoter_pledge_pct",), "%"),
    ):
        value = _first_non_null(fundamentals, *aliases)
        if value is None and key == "home_piotroski":
            value = (feature or {}).get("piotroski_f")
        elif value is None and key == "home_altman":
            value = (feature or {}).get("altman_z")
        elif value is None and key == "home_pledge":
            value = (feature or {}).get("promoter_pledge_pct")
        fundamental_keys.append(add_metric(key, label, value, suffix))

    enrichment = metrics["stage3_enrichment"]
    options_news_items = []
    if enrichment is None:
        key = add_metric(
            "home_enrichment_missing",
            "Options & News",
            "Not enriched in DB yet",
        )
        options_news_items.append([key, "Options & News"])
    else:
        derivatives = enrichment.get("derivatives")
        derivatives = derivatives if isinstance(derivatives, dict) else {}
        if not metrics["is_fno"]:
            derivatives = {}
        news = enrichment.get("news_and_consensus")
        news = news if isinstance(news, dict) else {}
        for key, label, source, aliases in (
            (
                "home_pcr",
                "PCR",
                derivatives,
                ("pcr", "pcr_oi", "pcr_volume", "put_call_ratio"),
            ),
            ("home_max_pain", "Max Pain", derivatives, ("max_pain",)),
            (
                "home_atm_iv",
                "ATM IV",
                derivatives,
                ("atm_iv", "atm_iv_pct", "atm_implied_volatility"),
            ),
            (
                "home_consensus",
                "Analyst consensus",
                news,
                ("analyst_consensus", "consensus", "consensus_label"),
            ),
        ):
            options_news_items.append(
                [add_metric(key, label, _first_non_null(source, *aliases)), label]
            )
        headlines = news.get("recent_headlines", news.get("headlines", []))
        if isinstance(headlines, list) and headlines:
            for index, article in enumerate(headlines[:7]):
                title = article.get("title") if isinstance(article, dict) else article
                if not title:
                    continue
                options_news_items.append(
                    [
                        add_metric(
                            f"home_headline_{index}",
                            "7-day headline",
                            title,
                        ),
                        f"Headline {index + 1}",
                    ]
                )
        else:
            options_news_items.append(
                [
                    add_metric(
                    "home_headlines_missing",
                    "7-day headlines",
                    "Not enriched in DB yet",
                    ),
                    "7-day headlines",
                ]
            )
    row["homeTabs"] = [
        {
            "title": "Position & Risk",
            "items": list(zip(position_keys, (
                "Qty", "Invested Value", "Market Value", "Portfolio Weight %",
                "Unrealized P&L", "1D %", "1M %", "ATR Trailing Stop",
            ))),
        },
        {
            "title": "Technicals & Gate",
            "items": list(zip(gate_keys, (
                ["TECH SCORE (X/22)", "GATE WHY"]
                + [str(item.get("name") or "Indicator") for item in metrics["indicator_checks"]]
            ))),
        },
        {
            "title": "Fundamentals",
            "items": list(zip(fundamental_keys, (
                "Piotroski F-Score", "Altman Z-Score", "ROE", "ROCE",
                "Promoter Pledging %",
            ))),
        },
        {
            "title": "Options & News",
            "items": options_news_items,
        },
    ]


def _first_non_null(values: dict[str, Any], *keys: str) -> Any:
    return next((values[key] for key in keys if values.get(key) is not None), None)


def _refresh_holdings_research(tickers: set[str]) -> None:
    _cancel_holding_jobs()
    st.session_state["stock_context_cache"] = {}
    cache = st.session_state.get("stock_research_cache")
    if not isinstance(cache, dict):
        cache = {}
        st.session_state["stock_research_cache"] = cache
    for ticker in tickers:
        cache.pop(f"selected_stock_research_{ticker}", None)
        fetch_daily_history.clear(ticker)
        fetch_company_fundamentals.clear(ticker)
        fetch_company_news.clear(ticker)


def render_stock_holdings_table(
    display: pd.DataFrame,
    *,
    key: str,
    theme: str,
    layout: str = "equity",
    scanner_features: dict[str, dict[str, Any]] | None = None,
    scanner_published_at_ist: str | None = None,
) -> None:
    """Render holdings using the shared market-scanner table and detail panels."""
    cache = st.session_state.setdefault("stock_research_cache", {})
    if not isinstance(cache, dict):
        cache = {}
        st.session_state.stock_research_cache = cache
    from features.equities.scan_table import show_scan_table
    payload = []
    config: dict[str, object] = {}
    home_db_only = layout == "home_equity" and scanner_features is not None
    context_cache = st.session_state.setdefault("stock_context_cache", {})
    if not isinstance(context_cache, dict):
        context_cache = {}
        st.session_state["stock_context_cache"] = context_cache
    if not home_db_only:
        _collect_holding_jobs()
    jobs = st.session_state.setdefault("holding_research_jobs", {})
    connected = bool(st.session_state.get("token") and st.session_state.get("broker_state"))
    session_scanner_hydration = scanner_features is not None and connected
    broker = str(st.session_state.get("broker_name") or "")
    analytics_available = bool(str(configured_value("UPSTOX_ANALYTICS_TOKEN", "") or "").strip()) if connected else False
    if home_db_only:
        company_names = {}
    else:
        from features.equities.scanner import _load_indian_equity_master

        company_names = _listed_company_names(_load_indian_equity_master())
    scanner_features = scanner_features if isinstance(scanner_features, dict) else {}
    scanner_rows_by_index: dict[Any, dict[str, Any]] = {}
    for index, holding in display.iterrows():
        feature = scanner_features.get(
            holding_cache_key(holding.to_dict(), broker)
        )
        if isinstance(feature, dict):
            scanner_rows_by_index[index] = feature
    missing = set() if home_db_only else {
        _ticker_value(holding.get("Ticker"))
        for index, holding in display.iterrows()
        if _ticker_value(holding.get("Ticker"))
        and index not in scanner_rows_by_index
        and not session_scanner_hydration
        and not isinstance(
            cache.get(
                f"selected_stock_research_{_ticker_value(holding.get('Ticker'))}"
            ),
            dict,
        )
    }
    for ticker in missing:
        job_key = ("research", ticker)
        if job_key not in jobs:
            jobs[job_key] = _HOLDINGS_EXECUTOR.submit(_analyze_selected_stock, ticker)

    identities = set() if home_db_only else {
        identity for _, holding in display.iterrows()
        if connected
        and holding_cache_key(holding.to_dict(), broker) not in scanner_features
        and (identity := holding_identity(holding, layout, broker)) is not None
    }
    now = datetime.now(timezone.utc)
    for identity in identities:
        context_key = (*identity, analytics_available)
        entry = context_cache.get(context_key)
        if (isinstance(entry, tuple) and len(entry) == 2
                and isinstance(entry[0], datetime) and entry[0].tzinfo is not None
                and now - entry[0] < CONTEXT_TTL):
            continue
        context_cache.pop(context_key, None)
        job_key = ("context", context_key)
        if job_key not in jobs:
            jobs[job_key] = _HOLDINGS_EXECUTOR.submit(
                load_holding_context, identity, analytics_available=analytics_available
            )
    if jobs and not home_db_only:
        pending_research = sum(1 for kind, _ in jobs if kind == "research")
        if pending_research:
            st.caption(
                f"Stock research is running for {pending_research} holding(s) "
                "in the background; results appear as they complete."
            )
        else:
            st.caption("Stock context is loading in the background; you can switch tabs.")
        _watch_holding_jobs()
    for _, holding in display.iterrows():
        holding_index = holding.name
        ticker = _ticker_value(holding.get("Ticker"))
        if not ticker:
            continue
        feature_row = scanner_rows_by_index.get(holding_index)
        research = (
            _scanner_feature_research(feature_row)
            if feature_row is not None
            else cache.get(f"selected_stock_research_{ticker}")
        )
        if not isinstance(research, dict):
            research = {
                "signal": "Not rated",
                "reason": "Research is loading.",
                "errors": {},
            }
        raw_ticker = _ticker_value(holding.get("Ticker"))
        raw_key = _text(holding.get("Instrument_Key")).upper()
        exchange = "BSE" if raw_key.startswith("BSE_EQ|") or raw_ticker.endswith(".BO") else "NSE"
        company_name = company_names.get(
            (raw_ticker.removesuffix(".NS").removesuffix(".BO"), exchange)
        )
        if home_db_only:
            current_hash = st.session_state.get(
                "home_portfolio_ai_current_hash"
            )
            ai_state = st.session_state.get(
                "home_portfolio_ai_theses", {}
            )
            ai_state = (
                ai_state.get(current_hash)
                if isinstance(ai_state, dict)
                else None
            )
            ai_actions = (
                ai_state.get("thesis", {}).get("action_plan", [])
                if isinstance(ai_state, dict)
                and isinstance(ai_state.get("thesis"), dict)
                else []
            )
            symbol = raw_ticker.removesuffix(".NS").removesuffix(".BO").removesuffix("-EQ")
            ai_review = next(
                (
                    item
                    for item in ai_actions
                    if isinstance(item, dict)
                    and str(item.get("symbol") or "").upper() == symbol.upper()
                ),
                None,
            )
            symbol_base = (
                raw_ticker.removesuffix(".NS")
                .removesuffix(".BO")
                .removesuffix("-EQ")
            )
            suffix = ".BO" if exchange == "BSE" else ".NS"
            qualified_ticker = (
                raw_ticker
                if raw_ticker.endswith(suffix)
                else symbol_base + suffix
            )
            row = {
                "ticker": qualified_ticker,
                "cartTicker": qualified_ticker,
                "stockTicker": symbol_base,
                "label": (
                    f"{_text(holding.get('Company'), symbol_base)} ({exchange})"
                ),
                "exchange": exchange,
                "instrument_key": _text(holding.get("Instrument_Key")).upper(),
                "currency": "INR",
                "reason": research.get("reason", "Using the active cached scanner row."),
                "ind": {},
                "checks": [],
                "extraGroups": [],
                "extraSections": [],
            }
            _set_home_holding_tabs(
                row,
                holding,
                feature_row,
                float(st.session_state.get("home_total_portfolio_value", 0.0)),
                ai_review,
            )
            payload.append(row)
            config = {
                "signals": [
                    "ADD / STRONG BUY",
                    "BUY",
                    "WATCH",
                    "TRIM / EXIT",
                    "NOT RATED",
                ],
                "info": {},
                "checkInfo": {},
                "rawCols": [],
            }
            continue
        row, row_config = _build_holding_scan_row(
            holding, research, company_name=company_name
        )
        identity = holding_identity(holding, layout, broker) if connected else None
        if identity:
            row["currency"] = "INR"
        entry = (
            context_cache.get((*identity, analytics_available))
            if identity and feature_row is None
            else None
        )
        append_context_to_row(row, row_config, entry[1] if entry else None)
        if feature_row is not None:
            _append_scanner_feature_details(
                row, feature_row, research, scanner_published_at_ist
            )
        payload.append(row)
        config = row_config
    if not payload:
        st.info("No holdings with a mapped stock ticker are available for research.")
        return
    config["columns"] = (
        _home_equity_columns()
        if home_db_only
        else _holding_table_columns(layout)
    )
    config["homeEquity"] = home_db_only
    config["tableKey"] = key
    config["showColumnFilters"] = True
    if home_db_only:
        config["signals"] = [
            "ADD / STRONG BUY",
            "BUY",
            "WATCH",
            "TRIM / EXIT",
            "NOT RATED",
        ]
    tickers = {
        _ticker_value(value)
        for value in display.get("Ticker", pd.Series(dtype=str))
        if _ticker_value(value)
    }
    show_scan_table(
        payload,
        config,
        on_refresh=(
            None
            if home_db_only
            else lambda: _refresh_holdings_research(tickers)
        ),
    )
