from __future__ import annotations

import time

import pandas as pd

from services import stage_cache
from services import pipeline_jobs
from services.pipeline_jobs import _history_frame
from services.stage2_feature_gatekeeper import (
    GatekeeperConfig,
    apply_jev_gatekeeper_rules,
    compute_stage2_features,
)


def _history() -> pd.DataFrame:
    close = pd.Series(range(100, 160), dtype=float)
    return pd.DataFrame(
        {
            "open": close - 0.5,
            "high": close + 1,
            "low": close - 1,
            "close": close,
            "volume": 100_000,
        }
    )


def test_missing_history_is_an_empty_unknown_frame():
    frame = _history_frame(None)

    assert frame.empty
    assert {"open", "high", "low", "close", "volume"}.issubset(frame.columns)


def test_priority_stage3_includes_turso_string_encoded_fno_flags(monkeypatch):
    rows = [
        {
            "instrument_key": "NSE_EQ|ABC",
            "ticker": "ABC",
            "exchange": "NSE",
            "is_fno": "1",
            "ltp": 100,
            "volume": 100_000,
            "adx_14": 20,
        }
    ]
    calls = []
    monkeypatch.setattr(pipeline_jobs, "_job", lambda _key, operation: operation())
    monkeypatch.setattr(pipeline_jobs, "_access_token", lambda: "token")
    monkeypatch.setattr(
        pipeline_jobs,
        "read_equity_scanner_meta",
        lambda _universe: {"active_batch_id": "batch"},
    )
    monkeypatch.setattr(
        pipeline_jobs,
        "read_equity_scanner_features",
        lambda *_args: rows,
    )
    monkeypatch.setattr(pipeline_jobs, "load_cached_stage3_enrichment", lambda *_args: {})
    monkeypatch.setattr(
        pipeline_jobs,
        "get_stage3_enrichment_cached",
        lambda **kwargs: calls.append(kwargs),
    )

    result = pipeline_jobs.execute_priority_stage3_job()

    assert result == {"selected": 1, "completed": 1, "errors": 0}
    assert calls[0]["is_fno_eligible"] is True


def test_priority_stage3_refreshes_only_expired_enrichment_candidates(monkeypatch):
    rows = [
        {
            "instrument_key": "NSE_EQ|FRESH",
            "ticker": "FRESH",
            "exchange": "NSE",
            "is_fno": 1,
        },
        {
            "instrument_key": "BSE_EQ|STALE",
            "ticker": "STALE.BO",
            "exchange": "BSE",
            "is_fno": 1,
        },
    ]
    calls = []
    monkeypatch.setattr(pipeline_jobs, "_job", lambda _key, operation: operation())
    monkeypatch.setattr(pipeline_jobs, "_access_token", lambda: "token")
    monkeypatch.setattr(
        pipeline_jobs,
        "read_equity_scanner_meta",
        lambda _universe: {"active_batch_id": "batch"},
    )
    monkeypatch.setattr(
        pipeline_jobs,
        "read_equity_scanner_features",
        lambda *_args: rows,
    )
    monkeypatch.setattr(
        pipeline_jobs,
        "load_cached_stage3_enrichment",
        lambda *_args: {
            "NSE_EQ|FRESH": {
                "fetched_at": time.time() - 24 * 60 * 60,
                "cache_fresh": True,
            },
            "BSE_EQ|STALE": {
                "fetched_at": time.time() - 8 * 24 * 60 * 60,
                "cache_fresh": False,
            },
        },
    )
    monkeypatch.setattr(
        pipeline_jobs,
        "get_stage3_enrichment_cached",
        lambda **kwargs: calls.append(kwargs),
    )

    result = pipeline_jobs.execute_priority_stage3_job()

    assert result == {"selected": 1, "completed": 1, "errors": 0}
    assert [call["instrument_key"] for call in calls] == ["BSE_EQ|STALE"]


def test_compute_stage2_features_keeps_full_universe_and_unknown_fundamentals():
    universe = [
        {
            "instrument_key": "NSE_EQ|ABC",
            "symbol": "ABC",
            "segment": "NSE_EQ",
            "isin": "INABC",
            "is_fno": True,
        },
        {
            "instrument_key": "BSE_EQ|INABC",
            "symbol": "ABC.BO",
            "segment": "BSE_EQ",
            "isin": "INABC",
            "is_fno": False,
        },
    ]
    quotes = {
        key: {
            "last_price": 159,
            "volume": 100_000,
            "bid_ask_spread_pct": 0.1,
            "is_circuit_locked": False,
        }
        for key in ("NSE_EQ|ABC", "BSE_EQ|INABC")
    }
    histories = {
        key: _history() for key in ("NSE_EQ|ABC", "BSE_EQ|INABC")
    }

    features = compute_stage2_features(universe, quotes, histories)

    assert set(features["instrument_key"]) == {"NSE_EQ|ABC", "BSE_EQ|INABC"}
    assert features.set_index("instrument_key")["is_fno"].to_dict() == {
        "NSE_EQ|ABC": True,
        "BSE_EQ|INABC": False,
    }
    assert features["history_bars"].tolist() == [61, 61]
    assert features["piotroski_f"].isna().all()
    assert features["altman_z"].isna().all()
    assert features["row_payload"].map(lambda payload: "features" in payload).all()


def test_jev_rule_application_is_vectorized_and_leaves_missing_fundamentals_unknown():
    frame = pd.DataFrame(
        {
            "instrument_key": [f"NSE_EQ|S{i}" for i in range(6000)],
            "ltp": 25.0,
            "spread_pct": 0.2,
            "volume": 60_000,
            "adx_14": 20.0,
            "choppiness_14": 55.0,
            "piotroski_f": None,
            "altman_z": None,
            "promoter_pledge_pct": None,
            "history_bars": 60,
            "is_locked": False,
        }
    )
    config = {
        name: getattr(GatekeeperConfig(), name)
        for name in GatekeeperConfig.__dataclass_fields__
    }
    start = time.perf_counter()
    filtered = apply_jev_gatekeeper_rules(frame, config)
    elapsed = time.perf_counter() - start

    assert len(filtered) == 6000
    assert elapsed < 0.03


def test_jev_rules_parse_turso_lock_flags_and_reject_invalid_spreads():
    frame = pd.DataFrame(
        {
            "instrument_key": ["NSE_EQ|OPEN", "NSE_EQ|LOCKED", "NSE_EQ|INVALID"],
            "ltp": [25.0, 25.0, 25.0],
            "spread_pct": [0.2, 0.2, -100.0],
            "volume": [60_000, 60_000, 60_000],
            "adx_14": [20.0, 20.0, 20.0],
            "choppiness_14": [55.0, 55.0, 55.0],
            "history_bars": [60, 60, 60],
            "is_locked": ["0", "1", "0"],
        }
    )
    config = {
        name: getattr(GatekeeperConfig(), name)
        for name in GatekeeperConfig.__dataclass_fields__
    }

    filtered = apply_jev_gatekeeper_rules(frame, config)

    assert filtered["instrument_key"].tolist() == ["NSE_EQ|OPEN"]


def test_scanner_feature_snapshots_keep_two_batches_in_memory(monkeypatch):
    monkeypatch.setattr(stage_cache, "turso_is_configured", lambda: False)
    stage_cache._MEMORY_SCANNER_FEATURES.clear()
    row = {
        "instrument_key": "NSE_EQ|ABC",
        "ticker": "ABC",
        "exchange": "NSE",
        "row_payload": {"features": {"adx_14": 20}},
    }
    for batch_id, published_at in (
        ("20261203_090000_000000", 1_798_762_200.0),
        ("20261203_091500_000000", 1_798_763_100.0),
        ("20261203_093000_000000", 1_798_764_000.0),
    ):
        assert stage_cache.publish_equity_scanner_features(
            batch_id, "ALL_NSE_BSE", [row], published_at
        )

    meta = stage_cache.read_equity_scanner_meta()
    assert meta is not None
    assert meta["active_batch_id"] == "20261203_093000_000000"
    assert len(stage_cache._MEMORY_SCANNER_FEATURES["ALL_NSE_BSE"]) == 2
    assert stage_cache.read_equity_scanner_features(meta["active_batch_id"])[0][
        "row_payload"
    ] == row["row_payload"]
    assert stage_cache.read_equity_scanner_features(
        meta["active_batch_id"], instrument_keys=["NSE_EQ|OTHER"]
    ) == []
