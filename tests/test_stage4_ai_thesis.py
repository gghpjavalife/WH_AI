from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
import time
from unittest.mock import patch

import pytest
from google.genai import types as gemini_types

from services import stage4_ai_thesis as stage4
from services.stage4_ai_thesis import (
    DEFAULT_MODEL,
    JevFirewallError,
    TradeSignalResponse,
    build_governed_ai_payload,
    call_gemini_portfolio_thesis,
    call_gemini_structured_thesis,
    generate_governed_ai_thesis_cached,
    sanitize_trade_signal,
)


@pytest.fixture(autouse=True)
def isolate_stage4_cache():
    stage4._memory_theses.clear()
    stage4._lease_locks.clear()
    with (
        patch.object(stage4, "turso_is_configured", return_value=False),
        patch.object(stage4, "read_ai_thesis", return_value=None),
        patch.object(stage4, "upsert_ai_thesis"),
    ):
        yield


NOW = 1_700_000_000.0
KEY = "NSE_EQ|INE002A01018"


def _context(**kwargs):
    return build_governed_ai_payload(
        instrument_key=KEY,
        symbol="RELIANCE",
        exchange="NSE",
        stage0_macro={"^NSEI": {"close": 22_000}},
        stage1_quote={
            "last_price": 2500,
            "timestamp": NOW - 10,
            "is_circuit_locked": False,
            "vwap": 2490,
        },
        stage2_decision={
            "passed": True,
            "signal_tier": "BUY",
            "score": 0.8,
            "features": {"rsi_14": 56},
        },
        now_epoch=NOW,
        **kwargs,
    )


def _signal(**kwargs):
    values = {
        "symbol": "RELIANCE",
        "stance": "BUY",
        "confidence_score": 0.9,
        "time_horizon": "SWING_1_5D",
        "entry_price": 2500,
        "stop_loss": 2400,
        "target_price": 2700,
        "executive_thesis": "  A concise thesis.  ",
    }
    values.update(kwargs)
    return TradeSignalResponse(**values)


def test_firewall_blocks_missing_quote_circuit_lock_gate_rejection_and_default_staleness():
    base = {
        "instrument_key": KEY,
        "symbol": "RELIANCE",
        "exchange": "NSE",
        "stage0_macro": {},
        "stage2_decision": {"passed": True},
        "now_epoch": NOW,
    }
    with pytest.raises(JevFirewallError, match="Missing valid Stage 1"):
        build_governed_ai_payload(stage1_quote=None, **base)
    with pytest.raises(JevFirewallError, match="circuit-locked"):
        build_governed_ai_payload(
            stage1_quote={
                "last_price": 2500,
                "timestamp": NOW,
                "is_circuit_locked": True,
            },
            **base,
        )
    with pytest.raises(JevFirewallError, match="Gatekeeper"):
        build_governed_ai_payload(
            stage1_quote={"last_price": 2500, "timestamp": NOW},
            stage2_decision={"passed": False, "reject_reasons": ["LOW_VOLUME"]},
            **{key: value for key, value in base.items() if key != "stage2_decision"},
        )
    stale_context = build_governed_ai_payload(
        stage1_quote={"last_price": 2500, "timestamp": NOW - 901},
        **base,
    )
    assert stale_context.data_staleness_seconds["stage1_quote_age_s"] == 901
    assert any("STAGE1_QUOTE_STALE" in item for item in stale_context.missing_data_caveats)
    stale_context = build_governed_ai_payload(
        stage1_quote={"last_price": 2500, "timestamp": NOW - 2044},
        **base,
    )
    assert stale_context.data_staleness_seconds["stage1_quote_age_s"] == 2044
    assert any("STAGE1_QUOTE_STALE" in item for item in stale_context.missing_data_caveats)
    assert sanitize_trade_signal(_signal(), stale_context).confidence_score == 0.65
    with pytest.raises(JevFirewallError, match="future"):
        build_governed_ai_payload(
            stage1_quote={"last_price": 2500, "timestamp": NOW + 1},
            **base,
        )


def test_payload_audits_ages_caveats_and_compacts_optional_fields():
    context = build_governed_ai_payload(
        instrument_key=KEY,
        symbol="RELIANCE",
        exchange="NSE",
        stage0_macro={"^NSEI": {"close": 22_000}},
        stage1_quote={
            "last_price": 2500,
            "timestamp": NOW - 15,
            "unused_large_field": "not passed through",
        },
        stage2_decision={"passed": True, "features": {"rsi_14": 54}},
        stage3_enrichment={
            "fetched_at": NOW - 25,
            "derivatives": {"status": "NOT_FNO"},
            "news_and_consensus": {"status": "UNAVAILABLE"},
        },
        now_epoch=NOW,
        stage0_macro_fetched_at=NOW - 30,
    )
    assert context.data_staleness_seconds == {
        "stage0_macro_age_s": 30,
        "stage1_quote_age_s": 15,
        "stage3_enrichment_age_s": 25,
    }
    assert context.missing_data_caveats == [
        "FUNDAMENTALS_PENDING_OR_UNAVAILABLE",
        "DERIVATIVES_UNAVAILABLE (NOT_FNO)",
        "NEWS_CONSENSUS_UNAVAILABLE (UNAVAILABLE)",
    ]
    assert "unused_large_field" not in context.live_quote
    assert context.model_dump_json(exclude_none=True)


def test_payload_includes_compact_final_screened_candidate_cohort():
    context = build_governed_ai_payload(
        instrument_key=KEY,
        symbol="RELIANCE",
        exchange="NSE",
        stage0_macro={},
        stage1_quote={"last_price": 2500, "timestamp": NOW},
        stage2_decision={"passed": True, "features": {"rsi_14": 56}},
        screened_candidates=[
            {
                "symbol": "RELIANCE",
                "gatekeeper_score": 82,
                "last_price": 2500,
            },
            {
                "symbol": "TCS",
                "gatekeeper_score": 91,
                "last_price": 3500,
            },
        ],
        now_epoch=NOW,
    )

    assert [item["symbol"] for item in context.screened_candidates] == [
        "RELIANCE",
        "TCS",
    ]
    assert "screened_candidates" in context.model_dump_json(exclude_none=True)


def test_payload_passes_missing_stage3_database_warning_to_gemini_context():
    warning = (
        "Stage 3 data is not enriched in DB yet; do not infer options, analyst "
        "consensus, or recent headlines."
    )
    context = build_governed_ai_payload(
        instrument_key=KEY,
        symbol="RELIANCE",
        exchange="NSE",
        stage0_macro={},
        stage1_quote={"last_price": 2500, "timestamp": NOW},
        stage2_decision={"passed": True, "features": {"rsi_14": 56}},
        data_gap_warnings=[warning],
        now_epoch=NOW,
    )

    assert warning in context.missing_data_caveats


def test_firewall_rejects_mismatched_instrument_and_caveats_stale_enrichment():
    with pytest.raises(JevFirewallError, match="valid equity instrument key"):
        build_governed_ai_payload(
            instrument_key="NSE_FO|INE002A01018",
            symbol="RELIANCE",
            exchange="NSE",
            stage0_macro={},
            stage1_quote={"last_price": 2500, "timestamp": NOW},
            stage2_decision={"passed": True},
            now_epoch=NOW,
        )
    context = build_governed_ai_payload(
        instrument_key=KEY,
        symbol="RELIANCE",
        exchange="NSE",
        stage0_macro={},
        stage1_quote={"last_price": 2500, "timestamp": NOW},
        stage2_decision={"passed": True},
        stage3_enrichment={"fetched_at": NOW - 8 * 24 * 60 * 60},
        now_epoch=NOW,
        max_enrichment_age_seconds=30,
    )
    assert context.data_staleness_seconds["stage3_enrichment_age_s"] == 8 * 24 * 60 * 60
    assert any(
        "STAGE3_ENRICHMENT_STALE" in item for item in context.missing_data_caveats
    )


def test_stage4_thesis_cache_ttl_remains_fifteen_minutes():
    assert stage4.DEFAULT_TTL_SECONDS == 15 * 60


def test_sanitizer_clamps_confidence_and_enforces_bullish_and_bearish_geometry():
    context = _context()
    bullish = sanitize_trade_signal(
        _signal(confidence_score=1.5, stop_loss=2510, target_price=2490),
        context,
    )
    assert bullish.confidence_score == 0.65
    assert bullish.stop_loss is None
    assert bullish.target_price is None
    assert bullish.entry_price == 2500
    assert "FUNDAMENTALS_PENDING_OR_UNAVAILABLE" in bullish.data_gap_warnings
    assert "INVALID_BULLISH_STOP_LOSS_REMOVED" in bullish.data_gap_warnings
    assert "INVALID_BULLISH_TARGET_REMOVED" in bullish.data_gap_warnings

    bearish = sanitize_trade_signal(
        _signal(stance="SELL", stop_loss=2400, target_price=2600),
        context,
    )
    assert bearish.stop_loss is None
    assert bearish.target_price is None
    assert bearish.risk_reward_ratio is None
    assert "INVALID_BEARISH_STOP_LOSS_REMOVED" in bearish.data_gap_warnings
    assert "INVALID_BEARISH_TARGET_REMOVED" in bearish.data_gap_warnings


def test_sanitizer_calculates_directional_risk_reward_and_rejects_wrong_symbol():
    context = _context()
    bullish = sanitize_trade_signal(_signal(), context)
    assert bullish.risk_reward_ratio == 2.0
    with pytest.raises(ValueError, match="different stock symbol"):
        sanitize_trade_signal(_signal(symbol="OTHER"), context)


def test_gemini_call_uses_schema_and_sanitizes_response():
    context = _context()
    response = _signal(confidence_score=1.2).model_dump_json()
    request_models = []

    def generate_content(self, **kwargs):
        request_models.append(kwargs["model"])
        return type("Response", (), {"text": response})()

    client = type(
        "Client",
        (),
        {
            "models": type(
                "Models",
                (),
                {"generate_content": generate_content},
            )()
        },
    )()
    with (
        patch("services.stage4_ai_thesis.genai", type("Genai", (), {"Client": lambda **_: client})),
        patch(
            "services.stage4_ai_thesis.types",
            type(
                "Types",
                (),
                {
                    "GenerateContentConfig": lambda **kwargs: kwargs,
                    "Schema": lambda **kwargs: kwargs,
                    "Type": type(
                        "Type",
                        (),
                        {
                            "STRING": "STRING",
                            "NUMBER": "NUMBER",
                            "ARRAY": "ARRAY",
                            "OBJECT": "OBJECT",
                        },
                    ),
                },
            ),
        ),
    ):
        result = call_gemini_structured_thesis(context, "test-key")
    assert result.confidence_score == 0.65
    assert DEFAULT_MODEL == "gemini-3.8-flash"
    assert request_models == ["gemini-3.8-flash"]


def test_gemini_response_schema_uses_supported_schema_fields():
    from services.stage4_ai_thesis import _gemini_response_schema

    schema = _gemini_response_schema(gemini_types)
    serialized = schema.model_dump(by_alias=True, exclude_none=True)
    assert serialized["type"] == "OBJECT"
    assert serialized["properties"]["stance"]["enum"] == [
        "STRONG_BUY",
        "BUY",
        "HOLD",
        "AVOID",
        "SELL",
    ]
    assert "additionalProperties" not in str(serialized)


def test_portfolio_gemini_call_is_single_and_uses_deterministic_concentration():
    response_text = (
        '{"portfolio_health_summary":"Diversified portfolio.",'
        '"top3_concentration_pct":99,'
        '"sector_exposure":[{"sector":"Incorrect","weight_pct":100}],'
        '"cash_deployment_guidance":"Deploy cautiously.",'
        '"action_plan":[{"symbol":"ABC","action":"HOLD",'
        '"confidence_pct":82,"target_price":130,"trailing_stop":110,'
        '"rationale":"Cached technicals are constructive."}]}'
    )
    calls = []

    def generate_content(self, **kwargs):
        calls.append(kwargs)
        return type("Response", (), {"text": response_text})()

    client = type(
        "Client",
        (),
        {
            "models": type(
                "Models",
                (),
                {"generate_content": generate_content},
            )(),
        },
    )()
    fake_types = type(
        "Types",
        (),
        {
            "GenerateContentConfig": lambda **kwargs: kwargs,
            "Schema": lambda **kwargs: kwargs,
            "Type": type(
                "Type",
                (),
                {
                    "STRING": "STRING",
                    "NUMBER": "NUMBER",
                    "ARRAY": "ARRAY",
                    "OBJECT": "OBJECT",
                },
            ),
        },
    )
    payload = {
        "holdings": [{"symbol": "ABC"}],
        "portfolio_metrics": {
            "top3_concentration_pct": 24.8,
            "sector_exposure": [{"sector": "Technology", "weight_pct": 24.8}],
        },
    }
    with (
        patch.object(stage4, "genai", type("Genai", (), {"Client": lambda **_: client})),
        patch.object(stage4, "types", fake_types),
    ):
        result = call_gemini_portfolio_thesis(payload, "test-key")

    assert len(calls) == 1
    assert calls[0]["model"] == DEFAULT_MODEL
    assert result["top3_concentration_pct"] == 24.8
    assert result["sector_exposure"] == [
        {"sector": "Technology", "weight_pct": 24.8}
    ]
    assert result["action_plan"][0]["action"] == "HOLD"


def test_cached_entrypoint_reuses_context_model_and_account_scoped_result(tmp_path):
    context = _context()
    signal = _signal().model_dump()
    db_path = tmp_path / "thesis.sqlite3"
    with patch(
        "services.stage4_ai_thesis.call_gemini_structured_thesis",
        return_value=TradeSignalResponse(**signal),
    ) as call:
        first = generate_governed_ai_thesis_cached(
            context, "key-one", db_path=db_path
        )
        second = generate_governed_ai_thesis_cached(
            context, "key-one", db_path=db_path
        )
        other_account = generate_governed_ai_thesis_cached(
            context, "key-two", db_path=db_path
        )
    assert first["cache_source"] == "LIVE_LLM"
    assert second["cache_source"] == "CACHE"
    assert other_account["cache_source"] == "LIVE_LLM"
    assert call.call_count == 2
    assert not db_path.exists()


def test_concurrent_cached_requests_share_one_generation(tmp_path):
    context = _context()
    calls = 0
    lock = threading.Lock()

    def generate(*_args, **_kwargs):
        nonlocal calls
        with lock:
            calls += 1
        time.sleep(0.15)
        return _signal()

    db_path = tmp_path / "concurrent.sqlite3"
    with patch("services.stage4_ai_thesis.call_gemini_structured_thesis", side_effect=generate):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(
                    lambda _: generate_governed_ai_thesis_cached(
                        context, "test-key", db_path=db_path
                    ),
                    range(2),
                )
            )
    assert calls == 1
    assert {result["cache_source"] for result in results} == {"LIVE_LLM", "CACHE"}
    assert not db_path.exists()


def test_batch_runner_deduplicates_and_limits_work_to_30_stock_chunks_and_three_workers():
    base = _context()
    contexts = [
        base.model_copy(
            update={
                "instrument_key": f"NSE_EQ|STOCK{index}",
                "symbol": f"STOCK{index}",
            }
        )
        for index in range(61)
    ]
    contexts.append(contexts[0])
    active = 0
    max_active = 0
    lock = threading.Lock()
    progress = []

    def generate(context, **_kwargs):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.005)
        with lock:
            active -= 1
        return {
            "cache_source": "CACHE",
            "thesis": {
                "symbol": context.symbol,
                "confidence_score": 0.8,
            },
        }

    with patch.object(
        stage4, "generate_governed_ai_thesis_cached", side_effect=generate
    ):
        results, errors = stage4.run_batch_ai_thesis_for_passed_stocks(
            contexts,
            "test-key",
            progress_callback=progress.append,
        )

    assert len(results) == 61
    assert errors == {}
    assert max_active <= 3
    assert {event["chunk"] for event in progress} == {1, 2, 3}
    assert progress[-1]["completed"] == 61


def test_batch_runner_honors_numeric_retry_after_for_rate_limits():
    context = _context()
    rate_limit = RuntimeError("429 rate limit")
    rate_limit.response = type("Response", (), {"headers": {"Retry-After": "7"}})()
    generate = patch.object(
        stage4,
        "generate_governed_ai_thesis_cached",
        side_effect=[
            rate_limit,
            {"cache_source": "CACHE", "thesis": {"symbol": context.symbol}},
        ],
    )
    with generate, patch.object(stage4.time, "sleep") as sleep:
        results, errors = stage4.run_batch_ai_thesis_for_passed_stocks(
            [context], "test-key"
        )

    assert errors == {}
    assert context.instrument_key in results
    sleep.assert_called_once_with(7.0)
