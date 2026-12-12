"""Pure helpers for the Home equity table and its session-scoped AI review."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from typing import Any


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _first(mapping: Mapping[str, Any], *keys: str) -> Any:
    return next((mapping[key] for key in keys if mapping.get(key) is not None), None)


def _feature_parts(feature: Mapping[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any]]:
    source = dict(feature) if isinstance(feature, Mapping) else {}
    payload = source.get("row_payload")
    payload = dict(payload) if isinstance(payload, Mapping) else {}
    return source, payload


def _horizon(source: Mapping[str, Any], payload: Mapping[str, Any]) -> str:
    decision = payload.get("decision")
    decision = decision if isinstance(decision, Mapping) else {}
    current = source.get("current_scanner_decision")
    current = current if isinstance(current, Mapping) else {}
    classification = _first(current, "investment_classification") or _first(
        decision, "investment_classification"
    )
    classification = classification if isinstance(classification, Mapping) else {}
    raw = str(
        _first(source, "horizon_tag")
        or _first(classification, "investment_tag", "horizon_tag")
        or _first(current, "horizon_tag")
        or _first(decision, "horizon_tag", "investment_tag")
        or "—"
    ).strip().upper()
    return {
        "SHORT + LONG": "3–12M • 3Y+",
        "SHORT-TERM": "3–12M",
        "SHORT_TERM": "3–12M",
        "LONG-TERM": "3Y+",
        "LONG_TERM": "3Y+",
    }.get(raw, raw if raw in {"3–12M", "3Y+", "REJECT", "—"} else "REJECT")


def _action(source: Mapping[str, Any], payload: Mapping[str, Any], positive: int | None, horizon: str) -> str:
    decision = payload.get("decision")
    decision = decision if isinstance(decision, Mapping) else {}
    current = source.get("current_scanner_decision")
    current = current if isinstance(current, Mapping) else {}
    tier = str(
        _first(current, "signal_tier", "recommendation")
        or _first(decision, "signal_tier", "recommendation")
        or ""
    ).strip().upper().replace("_", " ")
    passed = _first(current, "passed")
    if passed is None:
        passed = _first(decision, "passed")
    if horizon == "REJECT" or passed is False or tier == "REJECTED" or (
        positive is not None and positive < 8
    ):
        return "TRIM / EXIT"
    if positive is None and not tier and passed is None:
        return "NOT RATED"
    if positive is not None and 8 <= positive <= 11:
        return "WATCH"
    if tier in {"STRONG BUY", "ADD"} and passed is True:
        return "ADD / STRONG BUY"
    if tier == "BUY" and passed is True:
        return "BUY"
    return "WATCH"


def home_rebalance_add_budget(
    total_portfolio_value: float,
    available_cash: float,
    add_recommendation_count: int,
) -> float:
    """Split the existing cash/5%-of-portfolio cap across ADD recommendations."""
    cash = max(0.0, available_cash)
    add_budget = min(cash, total_portfolio_value * 0.05)
    return add_budget / add_recommendation_count if add_recommendation_count else 0.0


def home_rebalance_order_quantity(
    action: str,
    holding_quantity: int,
    price: float,
    per_add_budget: float,
) -> int:
    """Return the signed whole-share quantity used by Home rebalance suggestions."""
    if action == "ADD":
        order_quantity = int(per_add_budget // price) if price > 0 else 0
        return order_quantity
    order_quantity = (
        max(1, int(holding_quantity * 0.25)) if holding_quantity else 0
    )
    return -min(order_quantity, holding_quantity)


def holding_research_metrics(
    holding: Mapping[str, Any],
    feature: Mapping[str, Any] | None,
    total_portfolio_value: float,
    ai_review: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Derive research fields without replacing broker-reported position values."""
    source, payload = _feature_parts(feature)
    features = payload.get("features")
    features = features if isinstance(features, Mapping) else {}
    scanner_fields = payload.get("scanner_fields")
    scanner_fields = scanner_fields if isinstance(scanner_fields, Mapping) else {}
    quote = payload.get("quote")
    quote = quote if isinstance(quote, Mapping) else {}
    research_maps = [
        source,
        quote,
        payload,
        features,
        scanner_fields,
        *(
            candidate
            for name in ("technical", "technicals", "indicators", "scan", "scanner")
            if isinstance((candidate := payload.get(name)), Mapping)
        ),
    ]
    qty = _number(_first(holding, "Qty", "quantity")) or 0.0
    ltp = _number(_first(holding, "LTP", "ltp")) or 0.0
    avg_cost = _number(_first(holding, "Avg_Price", "avg_cost")) or 0.0
    market_value = _number(_first(holding, "Market_Value", "Mkt_Value"))
    if market_value is None:
        market_value = abs(qty * ltp)
    pnl = _number(_first(holding, "P&L", "PnL"))
    if pnl is None:
        pnl = qty * (ltp - avg_cost)
    invested = abs(qty * avg_cost)
    return_pct = _number(_first(holding, "Returns_%", "Return_%"))
    if return_pct is None:
        return_pct = pnl / invested * 100 if invested else 0.0
    weight_pct = (
        abs(market_value) / total_portfolio_value * 100
        if total_portfolio_value > 0
        else 0.0
    )
    daily_candidates = [
        _number(
            _first(
                holding,
                "Daily_Change_%",
                "Daily_change_%",
                "Change_%",
                "day_change_pct",
                "chg",
            )
        ),
        _number(_first(source, "return_1d_pct", "change_pct")),
        _number(
            _first(quote, "change_pct", "daily_change_pct", "change_percent")
        ),
        *(
            _number(
                _first(
                    research_map,
                    "return_1d_pct",
                    "daily_change_pct",
                    "Daily_Change_%",
                    "Daily_change_%",
                    "change_pct",
                )
            )
            for research_map in research_maps[2:]
        ),
    ]
    daily_change = next(
        (value for value in daily_candidates if value not in (None, 0.0)),
        next((value for value in daily_candidates if value is not None), None),
    )

    def cached_return(period: str) -> float | None:
        aliases = (
            f"return_{period}_pct",
            f"Return_{period}_%",
            f"return_{period}",
        )
        return next(
            (
                number
                for research_map in research_maps
                if (number := _number(_first(research_map, *aliases)))
                is not None
            ),
            None,
        )

    return_1m = cached_return("1m")
    return_3m = cached_return("3m")

    positive = _number(_first(source, "positive_checks"))
    if positive is None:
        positive = _number(_first(features, "positive_checks"))
    positive_count = int(positive) if positive is not None else None
    horizon = _horizon(source, payload)
    action = _action(source, payload, positive_count, horizon)
    indicator_checks: list[dict[str, Any]] = []
    try:
        from features.equities.pipeline import _technical_indicator_checks

        indicator_checks = [
            {"name": label, "value": value, "status": status}
            for label, value, status in _technical_indicator_checks(dict(features))
        ]
    except (ImportError, TypeError, ValueError):
        indicator_checks = [
            {"name": str(name).replace("_", " ").title(), "value": value, "status": "Unavailable"}
            for name, value in features.items()
        ]

    decision = payload.get("decision")
    decision = decision if isinstance(decision, Mapping) else {}
    current = source.get("current_scanner_decision")
    current = current if isinstance(current, Mapping) else {}
    reason = str(
        _first(current, "gate_why_reason")
        or _first(decision, "gate_why_reason")
        or ""
    ).strip()
    rel_volume = _number(_first(features, "rvol_20"))
    piotroski = _first(source, "piotroski_f")
    if piotroski is None:
        fundamentals = payload.get("fundamentals")
        fundamentals = fundamentals if isinstance(fundamentals, Mapping) else {}
        piotroski = _first(fundamentals, "piotroski_f", "piotroski_f_score")
    if horizon == "REJECT":
        gate_why = "Horizon REJECT"
    elif action == "TRIM / EXIT":
        gate_why = reason or (
            f"Tech {positive_count}/22 • Below minimum"
            if positive_count is not None
            else "Jev Gate Rejected"
        )
    elif rel_volume is not None and rel_volume < 1:
        gate_why = f"Tech {positive_count if positive_count is not None else '—'}/22 • Low Rel Vol"
    elif piotroski is not None and _number(piotroski) is not None and _number(piotroski) <= 3:
        gate_why = f"Weak Fund. (F{_number(piotroski):g})"
    elif action in {"ADD / STRONG BUY", "BUY"}:
        gate_why = "All Gates Passed"
    elif positive_count is not None:
        gate_why = f"Tech {positive_count}/22 • Watch"
    else:
        gate_why = "Research unavailable"

    indicator_values = [
        [item["name"], item["value"], item["status"]]
        for item in indicator_checks
    ]
    enrichment = source.get("stage3_enrichment")
    enrichment = enrichment if isinstance(enrichment, Mapping) else None
    raw_fundamentals = payload.get("fundamentals")
    raw_fundamentals = (
        raw_fundamentals if isinstance(raw_fundamentals, Mapping) else {}
    )
    fundamental_source = {
        "piotroski_f": _first(source, "piotroski_f"),
        "altman_z": _first(source, "altman_z"),
        "promoter_pledge_pct": _first(source, "promoter_pledge_pct"),
        **dict(raw_fundamentals),
    }
    fund_grade = _first(current, "fund_grade_label") or _first(
        decision, "fund_grade_label"
    )
    if fund_grade is None:
        f_score = _number(
            _first(fundamental_source, "piotroski_f", "piotroski_f_score")
        )
        fund_grade = (
            "Strong"
            if f_score is not None and f_score >= 7
            else "Weak"
            if f_score is not None and f_score <= 3
            else "Moderate"
            if f_score is not None
            else None
        )
    instrument = payload.get("instrument")
    instrument = instrument if isinstance(instrument, Mapping) else {}
    sector = str(
        _first(source, "sector")
        or _first(fundamental_source, "sector", "industry")
        or _first(instrument, "sector", "industry")
        or "Unknown"
    )
    atr = _number(_first(features, "atr_14"))
    atr_stop = ltp - 2 * atr if atr is not None and ltp > 0 else None
    review_text = "—"
    if isinstance(ai_review, Mapping):
        review_action = str(ai_review.get("action") or "").upper()
        confidence = _number(ai_review.get("confidence_pct"))
        if review_action in {"ADD", "HOLD", "TRIM"} and confidence is not None:
            review_text = f"{review_action} ({confidence:.0f}%)"
    raw_is_fno = _first(source, "is_fno")
    if raw_is_fno is None:
        raw_is_fno = _first(instrument, "is_fno")
    if raw_is_fno is None:
        raw_is_fno = _first(payload, "is_fno")
    is_fno = raw_is_fno is True or raw_is_fno == 1
    return {
        "action": action,
        "weight_pct": weight_pct,
        "pnl": pnl,
        "return_pct": return_pct,
        "daily_change_pct": daily_change,
        "ltp": ltp,
        "avg_cost": avg_cost,
        "market_value": market_value,
        "horizon": horizon,
        "positive_checks": positive_count,
        "gate_why": gate_why,
        "ai_review": review_text,
        "qty": qty,
        "invested_value": invested,
        "return_1m_pct": return_1m,
        "return_3m_pct": return_3m,
        "atr_14": atr,
        "atr_trailing_stop": atr_stop,
        "indicator_checks": indicator_checks,
        "indicator_values": indicator_values,
        "features": dict(features),
        "fundamentals": dict(fundamental_source),
        "fund_grade": fund_grade,
        "stage3_enrichment": dict(enrichment) if enrichment else None,
        "sector": sector,
        "is_fno": is_fno,
    }


def build_portfolio_ai_payload(
    holdings: Sequence[Mapping[str, Any]],
    scanner_features: Mapping[str, Mapping[str, Any]],
    *,
    broker: str,
    available_cash: float,
    active_batch_id: str | None,
    total_portfolio_value: float,
    trading_positions: Sequence[Mapping[str, Any]] = (),
    mutual_funds: Sequence[Mapping[str, Any]] = (),
    fno_positions: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Build the Gemini input from broker memory and cached scanner rows only."""
    from services.home_holdings_cache import holding_cache_key

    portfolio_rows = []
    data_gap_warnings = []
    for holding in holdings:
        identity = holding_cache_key(holding, broker)
        feature = scanner_features.get(identity) if identity else None
        metrics = holding_research_metrics(
            holding, feature, total_portfolio_value
        )
        ticker = str(
            _first(holding, "Ticker", "ticker", "symbol") or ""
        ).strip().upper().removesuffix(".NS").removesuffix(".BO").removesuffix("-EQ")
        if not ticker:
            continue
        if feature is None:
            warning = f"{ticker}: no active equity_scanner_features row is cached."
            data_gap_warnings.append(warning)
        elif metrics["stage3_enrichment"] is None:
            data_gap_warnings.append(
                f"{ticker}: Stage 3 options/news are not enriched in DB yet."
            )
        portfolio_rows.append(
            {
                "symbol": ticker,
                "exchange": str(
                    (feature or {}).get("exchange")
                    or holding.get("Exchange")
                    or "NSE"
                ),
                "sector": metrics["sector"],
                "broker_position": {
                    "weight_pct": metrics["weight_pct"],
                    "qty": metrics["qty"],
                    "avg_cost": metrics["avg_cost"],
                    "ltp": metrics["ltp"],
                    "market_value": metrics["market_value"],
                    "pnl": metrics["pnl"],
                    "return_pct": metrics["return_pct"],
                },
                "research": {
                    "action": metrics["action"],
                    "horizon": metrics["horizon"],
                    "tech_score": metrics["positive_checks"],
                    "fund_grade": metrics["fund_grade"],
                    "fundamentals": metrics["fundamentals"],
                    "technical_indicators": metrics["features"],
                    "atr_14": metrics["atr_14"],
                    "stage3_options_news": metrics["stage3_enrichment"],
                },
            }
        )
    sector_weights: dict[str, float] = {}
    for row in portfolio_rows:
        sector = str(row.get("sector") or "Unknown")
        position_weight = float(row["broker_position"]["weight_pct"])
        sector_weights[sector] = sector_weights.get(sector, 0.0) + position_weight
    trading_rows = []
    for position in trading_positions:
        ticker = str(_first(position, "Ticker", "ticker", "symbol") or "").strip().upper()
        quantity = _number(_first(position, "Qty", "quantity")) or 0.0
        average = _number(_first(position, "Avg_Price", "avg_cost")) or 0.0
        price = _number(_first(position, "LTP", "ltp")) or 0.0
        trading_rows.append(
            {
                "symbol": ticker,
                "quantity": quantity,
                "avg_cost": average,
                "ltp": price,
                "gross_exposure": abs(quantity * price),
                "weight_pct": (
                    abs(quantity * price) / total_portfolio_value * 100
                    if total_portfolio_value > 0
                    else 0.0
                ),
                "pnl": quantity * (price - average),
            }
        )
    fund_rows = []
    for fund in mutual_funds:
        name = str(_first(fund, "Fund", "Name", "ticker") or "").strip()
        units = _number(_first(fund, "Units", "units")) or 0.0
        average_nav = _number(_first(fund, "Avg_NAV", "avg_nav")) or 0.0
        latest_nav = _number(_first(fund, "Latest_NAV", "latest_nav")) or 0.0
        fund_rows.append(
            {
                "name": name,
                "isin": str(_first(fund, "ISIN", "isin") or ""),
                "units": units,
                "avg_nav": average_nav,
                "latest_nav": latest_nav,
                "invested_value": units * average_nav,
                "current_value": units * latest_nav,
                "weight_pct": (
                    units * latest_nav / total_portfolio_value * 100
                    if total_portfolio_value > 0
                    else 0.0
                ),
                "pnl": units * (latest_nav - average_nav),
            }
        )
    derivative_rows = [dict(position) for position in fno_positions]
    weights = sorted(
        [
            *(
                float(row["broker_position"]["weight_pct"])
                for row in portfolio_rows
            ),
            *(row["weight_pct"] for row in trading_rows),
            *(row["weight_pct"] for row in fund_rows),
            *(
                _number(position.get("weight_pct")) or 0.0
                for position in derivative_rows
            ),
        ],
        reverse=True,
    )
    return {
        "active_batch_id": active_batch_id,
        "available_cash": _number(available_cash) or 0.0,
        "total_portfolio_value": _number(total_portfolio_value) or 0.0,
        "portfolio_metrics": {
            "top3_concentration_pct": sum(weights[:3]),
            "asset_class_exposure_pct": {
                "equities": sum(
                    row["broker_position"]["weight_pct"] for row in portfolio_rows
                ),
                "trading_positions": sum(row["weight_pct"] for row in trading_rows),
                "mutual_funds": sum(row["weight_pct"] for row in fund_rows),
                "fno_positions": sum(
                    _number(position.get("weight_pct")) or 0.0
                    for position in derivative_rows
                ),
                "cash": (
                    (_number(available_cash) or 0.0) / total_portfolio_value * 100
                    if total_portfolio_value > 0
                    else 0.0
                ),
            },
            "sector_exposure": [
                {"sector": sector, "weight_pct": round(weight, 2)}
                for sector, weight in sorted(
                    sector_weights.items(), key=lambda item: (-item[1], item[0])
                )
            ],
        },
        "holdings": portfolio_rows,
        "asset_classes": {
            "equities": portfolio_rows,
            "trading_positions": trading_rows,
            "mutual_funds": fund_rows,
            "fno_positions": derivative_rows,
            "available_cash": _number(available_cash) or 0.0,
        },
        "trading_positions": trading_rows,
        "mutual_fund_holdings": fund_rows,
        "fno_positions": derivative_rows,
        "fno_positions_status": (
            "Available from the connected broker."
            if derivative_rows
            else "No F&O positions are available from the connected broker adapter."
        ),
        "data_gap_warnings": data_gap_warnings,
    }


def portfolio_payload_hash(payload: Mapping[str, Any], active_batch_id: str | None) -> str:
    safe_payload = dict(payload)
    safe_payload["active_batch_id"] = active_batch_id
    encoded = json.dumps(safe_payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
