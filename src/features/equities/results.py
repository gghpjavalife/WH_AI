"""Deterministic scanner ranking and presentation transformations."""

from __future__ import annotations

import math
import re
from typing import Any

RESULTS_PAGE_SIZE = 10
_SIGNAL_RANK = {
    "STRONG BUY": 0,
    "BUY": 1,
    "WATCH": 2,
    "HOLD": 2,
    "SELL": 3,
    "STRONG SELL": 4,
    "REJECTED": 5,
    "NOT RATED": 6,
}
_TOOLTIP_FORMATS = (
    ("As_of", "As of", "{}"),
    ("Daily_change_%", "Daily change", "{:+.2f}%"),
    ("SMA_20", "SMA 20", "₹{:,.2f}"),
    ("SMA_50", "SMA 50", "₹{:,.2f}"),
    ("SMA_200", "SMA 200", "₹{:,.2f}"),
    ("EMA_12", "EMA 12", "₹{:,.2f}"),
    ("EMA_26", "EMA 26", "₹{:,.2f}"),
    ("RSI_14", "RSI 14", "{:.1f}"),
    ("MACD", "MACD", "{:.3f}"),
    ("MACD_signal", "MACD signal", "{:.3f}"),
    ("MACD_histogram", "MACD histogram", "{:.3f}"),
    ("ATR_14", "ATR 14", "₹{:,.2f}"),
    ("ATR_%", "ATR %", "{:.2f}%"),
    ("ADX_14", "ADX 14", "{:.1f}"),
    ("Plus_DI_14", "+DI 14", "{:.1f}"),
    ("Minus_DI_14", "-DI 14", "{:.1f}"),
    ("CCI_20", "CCI 20", "{:.1f}"),
    ("MFI_14", "MFI 14", "{:.1f}"),
    ("OBV_change_20d", "OBV change 20d", "{:,.0f}"),
    ("Bollinger_lower", "Bollinger lower", "₹{:,.2f}"),
    ("Bollinger_middle", "Bollinger middle", "₹{:,.2f}"),
    ("Bollinger_upper", "Bollinger upper", "₹{:,.2f}"),
    ("Bollinger_width_%", "Bollinger width", "{:.2f}%"),
    ("Stochastic_%K", "Stochastic %K", "{:.1f}"),
    ("Stochastic_%D", "Stochastic %D", "{:.1f}"),
    ("Volatility_20d_annualized_%", "Volatility 20d", "{:.2f}%"),
    ("Return_1m_%", "Return 1m", "{:+.2f}%"),
    ("Return_3m_%", "Return 3m", "{:+.2f}%"),
    ("Average_volume_20d", "Avg volume 20d", "{:,.0f}"),
    ("Volume_vs_average", "Volume / average", "{:.2f}×"),
    ("52w_high", "52w high", "₹{:,.2f}"),
    ("52w_low", "52w low", "₹{:,.2f}"),
    ("52w_range_position_%", "52w range position", "{:.0f}%"),
)


def _format_tooltip_value(value: object, template: str) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number != number:
        return "n/a"
    return template.format(number if template != "{}" else value)


_POS, _NEG, _NEUTRAL = "#22C55E", "#F87171", "#E5E7EB"


def _num(row: dict[str, object], key: str) -> float:
    try:
        return float(row.get(key, float("nan")))
    except (TypeError, ValueError):
        return float("nan")


def _tone(row: dict[str, object], key: str) -> str:
    """Colour for an indicator value: green when bullish, red when bearish."""
    value = _num(row, key)
    if value != value:
        return _NEUTRAL
    price = _num(row, "Price")
    if key in {"Daily_change_%", "Return_1m_%", "Return_3m_%", "MACD_histogram",
               "CCI_20", "OBV_change_20d"}:
        good = value > 0
    elif key in {"SMA_20", "SMA_50", "SMA_200", "EMA_12", "EMA_26"}:
        good = price > value
    elif key == "RSI_14":
        good = 50 <= value <= 70
        if value > 70 or value < 40:
            good = False
        elif not good:
            return _NEUTRAL
    elif key == "MACD":
        good = value > _num(row, "MACD_signal")
    elif key == "Plus_DI_14":
        good = value > _num(row, "Minus_DI_14")
    elif key == "Minus_DI_14":
        good = value < _num(row, "Plus_DI_14")
    elif key == "MFI_14":
        good = value >= 50
    elif key == "Volume_vs_average":
        good = value >= 1
    elif key == "52w_range_position_%":
        good = value >= 50
    elif key == "Stochastic_%K":
        good = value > _num(row, "Stochastic_%D")
    else:
        return _NEUTRAL
    return _POS if good else _NEG


_INDICATOR_LINE = re.compile(
    r"^(.*?): (.*) \((Positive|Negative|Neutral|Unavailable)\)$"
)
_INDICATOR_GROUPS = (
    ("Trend", (("SMA_20", "20-day average"), ("SMA_50", "50-day average"),
               ("SMA_200", "200-day average"), ("EMA_12", "12-day EMA"),
               ("EMA_26", "26-day EMA"), ("ADX_14", "Trend strength (ADX)"),
               ("Plus_DI_14", "Buyers (+DI)"), ("Minus_DI_14", "Sellers (-DI)"))),
    ("Momentum", (("RSI_14", "RSI"), ("MACD", "MACD"), ("MACD_signal", "MACD signal"),
                  ("MACD_histogram", "MACD histogram"), ("Stochastic_%K", "Stochastic %K"),
                  ("Stochastic_%D", "Stochastic %D"), ("CCI_20", "CCI"),
                  ("MFI_14", "Money flow (MFI)"))),
    ("Risk and range", (("ATR_14", "Daily range (ATR)"), ("ATR_%", "ATR %"),
                        ("Volatility_20d_annualized_%", "Volatility 20d"),
                        ("Bollinger_lower", "Bollinger low"),
                        ("Bollinger_middle", "Bollinger mid"),
                        ("Bollinger_upper", "Bollinger high"),
                        ("Bollinger_width_%", "Band width"),
                        ("52w_low", "52-week low"), ("52w_high", "52-week high"),
                        ("52w_range_position_%", "Position in 52w range"))),
    ("Performance and volume", (("Daily_change_%", "Today"), ("Return_1m_%", "1 month"),
                                ("Return_3m_%", "3 months"),
                                ("Average_volume_20d", "Avg volume 20d"),
                                ("Volume_vs_average", "Volume vs average"),
                                ("OBV_change_20d", "OBV change 20d"))),
)
_WIKI = "https://en.wikipedia.org/wiki/"
_INV = "https://www.investopedia.com/terms/"
# key: (one-line meaning, learn-more link)
_INDICATOR_INFO = {
    "SMA_20": ("Average close of the last 20 days. Price above it = short-term strength.", _INV + "s/sma.asp"),
    "SMA_50": ("Average close of the last 50 days. A common medium-term trend line.", _INV + "s/sma.asp"),
    "SMA_200": ("Average close of the last 200 days. The classic long-term trend line.", _INV + "s/sma.asp"),
    "EMA_12": ("Exponential average that weights recent days more; fast trend.", _INV + "e/ema.asp"),
    "EMA_26": ("Slower exponential average; with the 12-day EMA it builds MACD.", _INV + "e/ema.asp"),
    "ADX_14": ("Trend strength, not direction. Above 25 means a strong trend.", _INV + "a/adx.asp"),
    "Plus_DI_14": ("+DI: buying pressure. Above -DI means buyers lead.", _INV + "a/adx.asp"),
    "Minus_DI_14": ("-DI: selling pressure. Above +DI means sellers lead.", _INV + "a/adx.asp"),
    "RSI_14": ("Momentum from 0-100. 50-70 is healthy; above 70 overheated, below 30 oversold.", _INV + "r/rsi.asp"),
    "MACD": ("Gap between 12 and 26-day EMAs. Rising means momentum is building.", _INV + "m/macd.asp"),
    "MACD_signal": ("9-day average of MACD. MACD above it is bullish.", _INV + "m/macd.asp"),
    "MACD_histogram": ("MACD minus its signal line. Positive and growing = rising momentum.", _INV + "m/macd.asp"),
    "Stochastic_%K": ("Where price closed in its recent range (0-100). Above 80 overbought.",
                      _INV + "s/stochasticoscillator.asp"),
    "Stochastic_%D": ("Smoothed %K. Crossovers hint at momentum shifts.", _INV + "s/stochasticoscillator.asp"),
    "CCI_20": ("Distance of price from its average. Above +100 strong, below -100 weak.",
               _INV + "c/commoditychannelindex.asp"),
    "MFI_14": ("RSI that includes volume. Above 80 overbought, below 20 oversold.", _INV + "m/mfi.asp"),
    "ATR_14": ("Average daily price range in rupees; a measure of volatility.", _INV + "a/atr.asp"),
    "ATR_%": ("ATR as a share of price; higher means a more volatile stock.", _INV + "a/atr.asp"),
    "Volatility_20d_annualized_%": ("How much the price swings, annualised, over 20 days.", _INV + "v/volatility.asp"),
    "Bollinger_lower": ("Lower band: 2 standard deviations under the 20-day average.", _INV + "b/bollingerbands.asp"),
    "Bollinger_middle": ("Middle band: the 20-day average.", _INV + "b/bollingerbands.asp"),
    "Bollinger_upper": ("Upper band: 2 standard deviations over the 20-day average.", _INV + "b/bollingerbands.asp"),
    "Bollinger_width_%": ("Band width; narrow bands often precede big moves.", _INV + "b/bollingerbands.asp"),
    "52w_low": ("Lowest price in the last 52 weeks.", _INV + "1/52weeklow.asp"),
    "52w_high": ("Highest price in the last 52 weeks.", _INV + "1/52weekhigh.asp"),
    "52w_range_position_%": ("Where price sits between the 52-week low (0%) and high (100%).",
                             _INV + "1/52weekhigh.asp"),
    "Daily_change_%": ("Price change versus the previous close.", _INV + "p/percentage-change.asp"),
    "Return_1m_%": ("Price change over about one month.", _INV + "r/rateofreturn.asp"),
    "Return_3m_%": ("Price change over about three months.", _INV + "r/rateofreturn.asp"),
    "Average_volume_20d": ("Average shares traded per day over 20 days; a liquidity gauge.", _INV + "v/volume.asp"),
    "Volume_vs_average": ("Today's volume divided by the 20-day average; above 1x is active.", _INV + "v/volume.asp"),
    "OBV_change_20d": ("On-balance volume change; positive suggests accumulation.", _INV + "o/onbalancevolume.asp"),
}
_CHECK_INFO_KEY = {
    "Price vs 20-day average": "SMA_20",
    "Price vs 12-day EMA": "EMA_12",
    "Price vs 26-day EMA": "EMA_26",
    "20-day vs 50-day trend": "SMA_50",
    "50-day vs 200-day trend": "SMA_200",
    "MACD momentum": "MACD",
    "MACD histogram": "MACD_histogram",
    "14-day RSI": "RSI_14",
    "ATR (14)": "ATR_14",
    "Bollinger bands (20, 2\u03c3)": "Bollinger_middle",
    "Stochastic (%K / %D)": "Stochastic_%K",
    "20-day annualized volatility": "Volatility_20d_annualized_%",
    "ADX / directional index (14)": "ADX_14",
    "CCI (20)": "CCI_20",
    "Money flow index (14)": "MFI_14",
    "20-day OBV change": "OBV_change_20d",
    "1-month return": "Return_1m_%",
    "3-month return": "Return_3m_%",
    "52-week range position": "52w_range_position_%",
    "Average volume confirmation": "Volume_vs_average",
}
_TONE_CLASS = {_POS: "pos", _NEG: "neg"}


def build_scan_table_payload(
        rows: list[dict[str, object]], labels: dict[str, str]
) -> tuple[list[dict[str, object]], dict[str, object]]:
    """Rows and settings for the interactive, browser-side results table."""
    base_raw_keys = [key for key, _, _ in _TOOLTIP_FORMATS]
    pipeline_raw_keys = sorted(
        {
            key
            for row in rows
            if isinstance(row.get("Pipeline_details"), dict)
               and isinstance(row["Pipeline_details"].get("raw_fields"), dict)
            for key, value in row["Pipeline_details"]["raw_fields"].items()
            if isinstance(key, str)
               and isinstance(value, (str, bool, int, float))
        }
    )
    raw_keys = [*base_raw_keys, *pipeline_raw_keys]
    payload = []
    for row in rows:
        symbol = str(row["Ticker"])
        source_label = labels.get(symbol, symbol)
        display_ticker = re.sub(r"\.(?:NS|BO)$", "", symbol, flags=re.IGNORECASE)
        cart_label = source_label
        exchange = str(row.get("Exchange") or "").strip().upper()
        listing = re.fullmatch(r"\s*(.*?)\s*·\s*(.*?)\s*\((NSE|BSE)\)\s*", source_label, re.IGNORECASE)
        if listing:
            base_ticker, company, exchange = listing.groups()
            suffix = ".NS" if exchange.upper() == "NSE" else ".BO"
            base_ticker = base_ticker.strip().upper().removesuffix(".NS").removesuffix(".BO")
            display_ticker = base_ticker
            cart_ticker = f"{base_ticker}{suffix}"
            cart_label = f"{base_ticker} · {company.strip()} ({exchange.upper()})"
        else:
            instrument_key = str(row.get("Instrument_key") or "").upper()
            if not exchange:
                exchange = (
                    "BSE"
                    if symbol.upper().endswith(".BO")
                       or instrument_key.startswith("BSE_EQ|")
                    else "NSE"
                    if symbol.upper().endswith(".NS")
                       or instrument_key.startswith("NSE_EQ|")
                    else ""
                )
            cart_ticker = (
                f"{display_ticker}{'.BO' if exchange == 'BSE' else '.NS'}"
                if exchange in {"NSE", "BSE"}
                else symbol
            )
        currency = row.get("currency")
        if not isinstance(currency, str) or not currency.strip():
            if symbol.upper().endswith((".NS", ".BO")) or re.search(
                    r"\((?:NSE|BSE)\)\s*$", source_label, re.IGNORECASE
            ) or exchange in {"NSE", "BSE"}:
                currency = "INR"
            else:
                currency = None
        fund_f = _num(row, "Piotroski_F")
        fund_z = _num(row, "Altman_Z")
        if fund_f is None and fund_z is None:
            fund_tone = "neu"
        elif (fund_f is not None and fund_f < 4) or (
                fund_z is not None and fund_z < 1.81
        ):
            fund_tone = "neg"
        elif fund_f is not None and fund_z is not None and fund_f >= 6 and fund_z >= 2.6:
            fund_tone = "pos"
        else:
            fund_tone = "warn"
        fund_grade = row.get("Fund_grade")
        if not fund_grade:
            fund_grade = (
                "—"
                if fund_f is None and fund_z is None
                else f"{'—' if fund_f is None else f'F{fund_f:g}'} • "
                     f"{'—' if fund_z is None else f'Z{fund_z:.1f}'}"
            )
        rsi_value = _num(row, "RSI_14")
        rsi_tone = (
            "pos"
            if rsi_value is not None and 50 <= rsi_value <= 70
            else "neg"
            if rsi_value is not None and (rsi_value > 75 or rsi_value < 35)
            else "warn"
            if rsi_value is not None
            else "neu"
        )
        raw_fno = row.get("Is_FNO")
        is_fno = (
                raw_fno is True
                or raw_fno == 1
                or str(raw_fno or "").strip().lower() in {"1", "true", "yes"}
        )
        checks = []
        structured = row.get("Indicator_checks")
        if structured is None:
            structured = [
                match.groups()
                for part in str(row.get("Indicator_signals", "")).split("; ")
                if (match := _INDICATOR_LINE.match(part))
            ]
        for name, value, state in structured:
            checks.append(
                [name, str(value), {"Positive": "p", "Negative": "n"}.get(state, "u")]
            )
        indicators = {
            key: [
                _format_tooltip_value(row[key], template),
                _TONE_CLASS.get(_tone(row, key), "neu"),
            ]
            for key, _, template in _TOOLTIP_FORMATS
            if key in row
        }
        pipeline_details = row.get("Pipeline_details")
        pipeline_details = (
            pipeline_details if isinstance(pipeline_details, dict) else {}
        )
        pipeline_raw_fields = pipeline_details.get("raw_fields")
        pipeline_raw_fields = (
            pipeline_raw_fields if isinstance(pipeline_raw_fields, dict) else {}
        )
        additional_indicators = pipeline_details.get("indicators")
        if isinstance(additional_indicators, dict):
            indicators.update(additional_indicators)
        payload.append(
            {
                "ticker": symbol,
                "instrument_key": str(row.get("Instrument_key") or ""),
                "cartTicker": cart_ticker,
                "label": cart_label,
                "displayTicker": display_ticker,
                "stockTicker": display_ticker,
                "exchange": exchange,
                "is_fno": is_fno,
                "ai_confidence": _num(row, "AI_confidence"),
                "ai_tier": (
                    "HIGH"
                    if _num(row, "AI_confidence") is not None
                       and _num(row, "AI_confidence") >= 80
                    else "MOD"
                    if _num(row, "AI_confidence") is not None
                       and _num(row, "AI_confidence") >= 55
                    else "LOW"
                    if _num(row, "AI_confidence") is not None
                    else None
                ),
                "currency": currency.strip().upper() if isinstance(currency, str) else None,
                "price": _num(row, "Price"),
                "chg": _num(row, "Daily_change_%"),
                "rsi": _num(row, "RSI_14"),
                "rsiTone": rsi_tone,
                "signal": str(row["Recommendation"]),
                "investment_tag": str(row.get("Investment_tag") or "REJECT"),
                "fund_grade": str(fund_grade),
                "fund_f": fund_f,
                "fund_z": fund_z,
                "fund_tone": fund_tone,
                "gate_why": str(row.get("Gate_why") or row.get("Reason") or "—"),
                "score": int(row.get("Signal_score", 0) or 0),
                "pos": int(row.get("Positive_signals", 0) or 0),
                "total": int(row.get("Total_signals", 0) or 0),
                "pass": bool(row.get("Passes_filters")),
                "m1": _num(row, "Return_1m_%"),
                "m3": _num(row, "Return_3m_%"),
                "vol": _num(row, "Volume_vs_average"),
                "reason": str(row.get("Reason", "")),
                "checks": checks,
                "ind": indicators,
                "extraGroups": pipeline_details.get("groups", []),
                "extraSections": pipeline_details.get("sections", []),
                "contextInfo": pipeline_details.get("context_info", {}),
                "groupRatings": pipeline_details.get("group_ratings", {}),
                "replaceGroups": pipeline_details.get("replace_groups", False),
                "raw": [
                    (
                        ("" if row.get(key) is None else row.get(key))
                        if key in base_raw_keys
                        else pipeline_raw_fields.get(key, "")
                    )
                    for key in raw_keys
                ],
            }
        )
    present = {row["signal"] for row in payload}
    pipeline_raw_types = []
    for key in pipeline_raw_keys:
        value = next(
            (
                row["Pipeline_details"]["raw_fields"][key]
                for row in rows
                if isinstance(row.get("Pipeline_details"), dict)
                   and isinstance(row["Pipeline_details"].get("raw_fields"), dict)
                   and key in row["Pipeline_details"]["raw_fields"]
            ),
            "",
        )
        pipeline_raw_types.append(
            "number" if isinstance(value, (int, float)) and not isinstance(value, bool) else "text"
        )
    config = {
        "signals": [s for s in _SIGNAL_RANK if s in present],
        "groups": [[title, [list(item) for item in items]] for title, items in _INDICATOR_GROUPS],
        "rawCols": [
            *[label for _, label, _ in _TOOLTIP_FORMATS],
            *pipeline_raw_keys,
        ],
        "rawTypes": [
            *[
                "text" if key == "As_of" else "number"
                for key, _, _ in _TOOLTIP_FORMATS
            ],
            *pipeline_raw_types,
        ],
        "rawIndicatorKeys": {
                                label: key for key, label, _ in _TOOLTIP_FORMATS
                            } | {key: key for key in pipeline_raw_keys},
        "rawInfo": {label: _INDICATOR_INFO[key][0] for key, label, _ in _TOOLTIP_FORMATS
                    if key in _INDICATOR_INFO} | {
                       "As of": "Date and time of the market-data snapshot."
                   } | {
                       key: "Cached fundamental data; no directional assessment is implied."
                       for key in pipeline_raw_keys
                   },
        "info": {key: list(value) for key, value in _INDICATOR_INFO.items()},
        "checkInfo": _CHECK_INFO_KEY,
    }
    return payload, config


_scan_table_payload = build_scan_table_payload


def stage4_ranked_shortlist(state: dict[str, Any]) -> list[dict[str, Any]]:
    results = state.get("stage4_results")
    rows = state.get("stage2_rows")
    if not isinstance(results, dict) or not isinstance(rows, list):
        return []
    shortlist = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = (
            str(row.get("Instrument_key") or row.get("instrument_key") or "")
            .strip()
            .upper()
            .replace(":", "|")
        )
        result = results.get(key)
        thesis = result.get("thesis") if isinstance(result, dict) else None
        if not isinstance(thesis, dict):
            continue
        try:
            confidence = float(thesis.get("confidence_score"))
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(confidence):
            continue
        shortlist.append(
            {
                "instrument_key": key,
                "ticker": str(row.get("Ticker") or thesis.get("symbol") or ""),
                "horizon": str(thesis.get("time_horizon") or ""),
                "confidence_score": confidence,
                "confidence": (
                    "HIGH"
                    if confidence >= 0.8
                    else "MEDIUM"
                    if confidence >= 0.55
                    else "LOW"
                ),
                "stance": str(thesis.get("stance") or ""),
                "entry": thesis.get("entry_price"),
                "stop": thesis.get("stop_loss"),
                "target": thesis.get("target_price"),
                "summary": str(thesis.get("executive_thesis") or ""),
            }
        )
    return sorted(
        shortlist,
        key=lambda item: (-item["confidence_score"], item["ticker"].casefold()),
    )
