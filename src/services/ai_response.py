import json
from math import isfinite
from typing import Any

from features.trades.rules import SECTOR_BY_TICKER


def normalize_portfolio_analysis_response(
        content: str | None,
        provider: str,
        live_prices: dict[str, float],
        allowed_candidates: set[str] | None,
) -> dict[str, Any]:
    """Validate provider JSON and normalize its assessment and trade targets."""
    if not content:
        raise RuntimeError(f"{provider} returned an empty analysis response.")
    try:
        result = json.loads(content)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{provider} returned invalid JSON.") from exc
    if not isinstance(result, dict):
        raise RuntimeError(f"{provider} returned an invalid portfolio analysis.")
    if not isinstance(result.get("cash_deployment_list"), list):
        raise RuntimeError(f"{provider} response is missing the required JSON fields.")
    if set(result) not in (
            {"analysis", "cash_deployment_list"},
            {"analysis", "assessment", "cash_deployment_list"},
    ):
        raise RuntimeError(f"{provider} returned unexpected top-level JSON fields.")
    analysis = result.get("analysis")
    if not isinstance(analysis, str):
        raise RuntimeError(f"{provider} analysis must be a string.")
    if "assessment" not in result:
        assessment = {
            "sentiment": "cautious",
            "summary": analysis,
            "strengths": [],
            "warnings": [
                "The provider did not return categorized assessment details."
            ],
            "suggestions": [],
        }
    else:
        assessment = result["assessment"]
    assessment_fields = {
        "sentiment",
        "summary",
        "strengths",
        "warnings",
        "suggestions",
    }
    if not isinstance(assessment, dict) or set(assessment) not in (
            assessment_fields,
            assessment_fields | {"scenarios"},
    ):
        raise RuntimeError(f"{provider} returned an invalid portfolio assessment.")
    if not isinstance(assessment["sentiment"], str) or assessment[
        "sentiment"
    ] not in {"positive", "cautious", "negative"}:
        raise RuntimeError(f"{provider} returned an invalid assessment sentiment.")
    if not isinstance(assessment["summary"], str) or not assessment["summary"].strip():
        raise RuntimeError(f"{provider} returned an empty assessment summary.")
    for category in ("strengths", "warnings", "suggestions"):
        entries = assessment[category]
        if (
                not isinstance(entries, list)
                or len(entries) > 5
                or any(not isinstance(item, str) or not item.strip() for item in entries)
        ):
            raise RuntimeError(
                f"{provider} returned invalid assessment {category}."
            )
    assessment.pop("scenarios", None)

    targets = []
    seen_tickers: set[str] = set()
    rejected_targets = 0
    normalized_live_prices = {
        str(ticker).strip().upper(): float(price)
        for ticker, price in live_prices.items()
        if isinstance(price, (int, float))
           and isfinite(float(price))
           and float(price) > 0
    }
    priced_tickers = set(normalized_live_prices)
    for target in result["cash_deployment_list"]:
        if not isinstance(target, dict):
            raise RuntimeError(f"{provider} returned a malformed trade target.")
        ticker = str(target.get("Ticker", "")).strip().upper()
        try:
            target_price = float(target.get("Target_Price"))
            entry_price = float(target.get("Entry_Price"))
            stop_loss = float(target.get("Stop_Loss"))
            risk_reward = float(target.get("Risk_Reward_Ratio"))
            score = float(target.get("Confidence_Score"))
        except (TypeError, ValueError) as exc:
            raise RuntimeError(
                f"{provider} returned invalid entry, target, stop, risk/reward, "
                "or confidence values."
            ) from exc
        if ticker not in priced_tickers:
            rejected_targets += 1
            continue
        if allowed_candidates is not None and ticker not in allowed_candidates:
            rejected_targets += 1
            continue
        if ticker in seen_tickers:
            rejected_targets += 1
            continue
        if (
                not all(
                    isfinite(value)
                    for value in (entry_price, target_price, stop_loss, risk_reward)
                )
                or stop_loss <= 0
                or entry_price <= stop_loss
                or target_price <= entry_price
                or risk_reward <= 0
                or not isfinite(score)
                or not 0 <= score <= 100
                or not isinstance(target.get("Reasoning"), str)
                or not isinstance(target.get("Entry_Rationale"), str)
                or not isinstance(target.get("Risk_Rationale"), str)
                or not isinstance(target.get("Holding_Period"), str)
        ):
            raise RuntimeError(
                f"{provider} returned an unsupported or invalid trade target."
            )
        seen_tickers.add(ticker)
        calculated_risk_reward = (target_price - entry_price) / (
                entry_price - stop_loss
        )
        targets.append(
            {
                "Ticker": ticker,
                "Current_Price": normalized_live_prices[ticker],
                "Entry_Price": entry_price,
                "Target_Price": target_price,
                "Stop_Loss": stop_loss,
                "Risk_Reward_Ratio": calculated_risk_reward,
                "Holding_Period": target["Holding_Period"],
                "Entry_Rationale": target["Entry_Rationale"],
                "Risk_Rationale": target["Risk_Rationale"],
                "Confidence_Score": score,
                "Reasoning": target["Reasoning"],
                "Sector": str(
                    target.get("Sector")
                    or SECTOR_BY_TICKER.get(ticker, "Unclassified")
                ).strip(),
            }
        )
    if rejected_targets:
        analysis += (
            f"\n\n{rejected_targets} recommendation(s) were excluded because "
            "they were duplicate or lacked a supported authenticated live quote."
        )
    return {
        "analysis": analysis,
        "assessment": assessment,
        "cash_deployment_list": targets,
    }
