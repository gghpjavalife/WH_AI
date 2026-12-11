"""Mutual-fund data validation."""

import pandas as pd

from core.constants import mutual_fund_column_names

_MUTUAL_FUND_COLUMNS = mutual_fund_column_names()


def validate_mutual_funds(frame: pd.DataFrame) -> pd.DataFrame:
    required = {"Fund", "Units", "Avg_NAV", "Latest_NAV"}
    if not required.issubset(frame.columns):
        raise ValueError(
            "Mutual-fund data must include Fund, Units, Avg_NAV, and "
            "Latest_NAV columns."
        )
    normalized = frame.copy()
    for column in ("Units", "Avg_NAV", "Latest_NAV"):
        normalized[column] = pd.to_numeric(normalized[column], errors="raise")
    if (
        normalized["Fund"].isna().any()
        or normalized["Fund"].astype(str).str.strip().eq("").any()
    ):
        raise ValueError("Every mutual-fund row must include a fund name.")
    normalized["Fund"] = normalized["Fund"].astype(str).str.strip()
    if (
        not normalized[["Units", "Avg_NAV", "Latest_NAV"]]
        .map(
            lambda value: pd.notna(value)
            and value < float("inf")
            and value > float("-inf")
        )
        .all()
        .all()
        or normalized["Units"].lt(0).any()
        or normalized["Avg_NAV"].lt(0).any()
        or normalized["Latest_NAV"].le(0).any()
    ):
        raise ValueError("The CSV contains invalid units, cost NAV, or latest NAV.")
    normalized["Folio"] = (
        normalized["Folio"].fillna("").astype(str) if "Folio" in normalized else ""
    )
    normalized["ISIN"] = (
        normalized["ISIN"].fillna("").astype(str) if "ISIN" in normalized else ""
    )
    normalized["NAV_Date"] = (
        normalized["NAV_Date"].fillna("").astype(str)
        if "NAV_Date" in normalized
        else ""
    )
    return normalized[_MUTUAL_FUND_COLUMNS]
