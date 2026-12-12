import math

from features.equities.pipeline import _stage4_ranked_shortlist
from features.equities.results import (
    build_scan_table_payload as build_scan_table_payload_from_results,
    stage4_ranked_shortlist,
)
from features.equities.scanner import build_scan_table_payload


def _thesis(confidence, **overrides):
    thesis = {
        "confidence_score": confidence,
        "time_horizon": "swing",
        "stance": "BUY",
        "entry_price": 100,
        "stop_loss": 95,
        "target_price": 115,
        "executive_thesis": "Existing summary",
        "symbol": "THESIS_SYMBOL",
    }
    thesis.update(overrides)
    return {"thesis": thesis}


def test_stage4_shortlist_keeps_finite_scores_and_orders_by_score_then_ticker():
    assert _stage4_ranked_shortlist is stage4_ranked_shortlist
    state = {
        "stage2_rows": [
            {"Instrument_key": "nse_eq:ZULU", "Ticker": "Zulu"},
            {"Instrument_key": "NSE_EQ|BETA", "Ticker": "Beta"},
            {"Instrument_key": "NSE_EQ|LOWER", "Ticker": "abc"},
            {"Instrument_key": "NSE_EQ|UPPER", "Ticker": "ABC"},
            {"Instrument_key": "NSE_EQ|MEDIUM", "Ticker": "Medium"},
            {"Instrument_key": "NSE_EQ|LOW", "Ticker": "Low"},
            {"Instrument_key": "NSE_EQ|INVALID", "Ticker": "Invalid"},
            {"Instrument_key": "NSE_EQ|INFINITE", "Ticker": "Infinite"},
            {"Instrument_key": "NSE_EQ|MISSING", "Ticker": "Missing"},
            "malformed row",
        ],
        "stage4_results": {
            "NSE_EQ|ZULU": _thesis(0.9),
            "NSE_EQ|BETA": _thesis(0.9),
            "NSE_EQ|LOWER": _thesis(0.9),
            "NSE_EQ|UPPER": _thesis(0.9),
            "NSE_EQ|MEDIUM": _thesis(0.55),
            "NSE_EQ|LOW": _thesis(0.54),
            "NSE_EQ|INVALID": _thesis("not-a-number"),
            "NSE_EQ|INFINITE": _thesis(math.inf),
            "NSE_EQ|MISSING": {},
        },
    }

    shortlist = _stage4_ranked_shortlist(state)

    assert [item["ticker"] for item in shortlist] == [
        "abc",
        "ABC",
        "Beta",
        "Zulu",
        "Medium",
        "Low",
    ]
    assert [item["confidence"] for item in shortlist] == [
        "HIGH",
        "HIGH",
        "HIGH",
        "HIGH",
        "MEDIUM",
        "LOW",
    ]
    assert shortlist[0] == {
        "instrument_key": "NSE_EQ|LOWER",
        "ticker": "abc",
        "horizon": "swing",
        "confidence_score": 0.9,
        "confidence": "HIGH",
        "stance": "BUY",
        "entry": 100,
        "stop": 95,
        "target": 115,
        "summary": "Existing summary",
    }


def test_scan_table_payload_preserves_listing_schema_score_tones_and_raw_order():
    assert build_scan_table_payload is build_scan_table_payload_from_results
    rows = [
        {
            "Ticker": "RELIANCE.NS",
            "Recommendation": "STRONG BUY",
            "Instrument_key": "NSE_EQ|RELIANCE",
            "Exchange": "NSE",
            "Price": 1234.5,
            "Daily_change_%": 1.234,
            "RSI_14": 65,
            "AI_confidence": 80,
            "Piotroski_F": 7,
            "Altman_Z": 3.2,
            "Signal_score": 17,
            "Positive_signals": 17,
            "Total_signals": 22,
            "Passes_filters": True,
            "Is_FNO": "yes",
            "Indicator_checks": [("MACD", "positive", "Positive")],
            "Pipeline_details": {
                "raw_fields": {"z_text": "cached", "a_metric": 12},
                "indicators": {"Pipeline rating": ["Ready", "pos"]},
            },
        },
        {
            "Ticker": "XYZ.BO",
            "Recommendation": "HOLD",
            "Price": None,
            "Signal_score": None,
            "Passes_filters": False,
            "Indicator_signals": "RSI: n/a (Unavailable)",
        },
    ]
    labels = {
        "RELIANCE.NS": "RELIANCE · Reliance Industries (NSE)",
    }

    payload, config = build_scan_table_payload(rows, labels)

    assert [item["ticker"] for item in payload] == ["RELIANCE.NS", "XYZ.BO"]
    first = payload[0]
    assert {
               key: first[key]
               for key in (
            "instrument_key",
            "cartTicker",
            "label",
            "displayTicker",
            "exchange",
            "is_fno",
            "ai_tier",
            "currency",
            "price",
            "rsiTone",
            "signal",
            "score",
            "pos",
            "total",
            "pass",
            "fund_tone",
            "checks",
        )
           } == {
               "instrument_key": "NSE_EQ|RELIANCE",
               "cartTicker": "RELIANCE.NS",
               "label": "RELIANCE · Reliance Industries (NSE)",
               "displayTicker": "RELIANCE",
               "exchange": "NSE",
               "is_fno": True,
               "ai_tier": "HIGH",
               "currency": "INR",
               "price": 1234.5,
               "rsiTone": "pos",
               "signal": "STRONG BUY",
               "score": 17,
               "pos": 17,
               "total": 22,
               "pass": True,
               "fund_tone": "pos",
               "checks": [["MACD", "positive", "p"]],
           }
    assert first["ind"]["Daily_change_%"] == ["+1.23%", "pos"]
    assert first["ind"]["Pipeline rating"] == ["Ready", "pos"]
    assert first["raw"][config["rawCols"].index("a_metric")] == 12
    assert first["raw"][config["rawCols"].index("z_text")] == "cached"
    assert config["rawCols"][-2:] == ["a_metric", "z_text"]
    assert config["rawTypes"][-2:] == ["number", "text"]
    assert config["signals"] == ["STRONG BUY", "HOLD"]
    assert payload[1]["currency"] == "INR"
    assert payload[1]["cartTicker"] == "XYZ.BO"
    assert math.isnan(payload[1]["price"])
    assert payload[1]["score"] == 0
    assert payload[1]["pass"] is False
    assert payload[1]["checks"] == [["RSI", "n/a", "u"]]
