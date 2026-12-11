from __future__ import annotations

import json
import time
import requests
from unittest.mock import patch

import pandas as pd

from services import stage_cache
from services import pipeline_jobs
from services.pipeline_jobs import _history_frame
from services.stage2_feature_gatekeeper import (
    GatekeeperConfig,
    apply_jev_gatekeeper_rules,
    compute_stage2_features,
    fundamental_grade_label,
    gate_why_reason,
    map_jev_signal,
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


def test_scanner_feature_reads_are_chunked_without_enrichment_join(monkeypatch):
    rows = [
        {
            "instrument_key": f"NSE_EQ|S{index:04}",
            "ticker": f"S{index:04}",
            "updated_at": "2026-12-05 10:00:00+05:30",
            "row_payload_json": json.dumps({"features": {"index": index}}),
        }
        for index in range(1001)
    ]
    monkeypatch.setattr(stage_cache, "turso_is_configured", lambda: True)
    with (
        patch.object(stage_cache, "_ensure_auxiliary_table"),
        patch.object(
            stage_cache,
            "execute_turso_query",
            side_effect=[rows[:1000], rows[1000:]],
        ) as query,
    ):
        result = stage_cache.read_equity_scanner_features("batch-1", "ALL_NSE_BSE")

    assert len(result) == 1001
    assert query.call_count == 2
    for call, offset in zip(query.call_args_list, (0, 1000)):
        statement, arguments = call.args
        assert "JOIN" not in statement.upper()
        assert "FROM equity_scanner_features" in statement
        assert "ORDER BY instrument_key LIMIT 1000 OFFSET ?" in statement
        assert arguments[-1] == offset


def test_secondary_enrichment_read_timeout_falls_back_to_embedded_data(
    monkeypatch, caplog
):
    monkeypatch.setattr(stage_cache, "turso_is_configured", lambda: True)
    with (
        patch.object(stage_cache, "_ensure_table"),
        patch.object(
            stage_cache,
            "execute_turso_query",
            side_effect=requests.exceptions.ReadTimeout("slow enrichment read"),
        ),
    ):
        result = stage_cache.read_stage_cache_many(
            "stock_enrichment", ["cache-key"]
        )

    assert result == {}
    assert "using embedded scanner data" in caplog.text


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
    published_batch_ids = []
    monkeypatch.setattr(pipeline_jobs, "_job", lambda _key, operation: operation())
    monkeypatch.setattr(pipeline_jobs, "_access_token", lambda: "token")
    monkeypatch.setattr(
        pipeline_jobs,
        "read_equity_scanner_meta",
        lambda _universe: {
            "active_batch_id": published_batch_ids[-1] if published_batch_ids else "batch",
            "stats": {},
        },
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
        lambda **kwargs: calls.append(kwargs)
        or {"derivatives": {"status": "OK"}, "news_and_consensus": {"status": "OK"}},
    )
    published = []
    monkeypatch.setattr(
        pipeline_jobs,
        "publish_equity_scanner_features",
        lambda *args: published.append(args)
        or published_batch_ids.append(args[0])
        or True,
    )

    result = pipeline_jobs.execute_priority_stage3_job()

    assert result == {"selected": 1, "completed": 1, "errors": 0}
    assert calls[0]["is_fno_eligible"] is True
    assert published[0][2][0]["row_payload"]["enrichment"]["derivatives"]["status"] == "OK"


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
    published_batch_ids = []
    monkeypatch.setattr(pipeline_jobs, "_job", lambda _key, operation: operation())
    monkeypatch.setattr(pipeline_jobs, "_access_token", lambda: "token")
    monkeypatch.setattr(
        pipeline_jobs,
        "read_equity_scanner_meta",
        lambda _universe: {
            "active_batch_id": published_batch_ids[-1] if published_batch_ids else "batch",
            "stats": {},
        },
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
        lambda **kwargs: calls.append(kwargs) or {"derivatives": {"status": "OK"}},
    )
    monkeypatch.setattr(
        pipeline_jobs,
        "publish_equity_scanner_features",
        lambda *args: published_batch_ids.append(args[0]) or True,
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


def test_one_month_return_uses_close_21_bars_ago_with_22_bars():
    history = _history().iloc[:22].copy()
    history.index = pd.date_range("2025-01-01", periods=22, freq="B")
    key = "NSE_EQ|ABC"
    quote = {
        "last_price": 122.0,
        "volume": 100_000,
        "bid_ask_spread_pct": 0.1,
        "timestamp": history.index[-1].strftime("%Y-%m-%dT12:00:00+05:30"),
    }

    result = compute_stage2_features(
        [{"instrument_key": key, "symbol": "ABC", "segment": "NSE_EQ"}],
        {key: quote},
        {key: history},
    ).iloc[0]

    expected = (122.0 - float(history.iloc[-22]["close"])) / float(
        history.iloc[-22]["close"]
    ) * 100
    assert result["return_1m_pct"] == expected
    assert result["row_payload"]["return_1m_pct"] == expected


def test_stage2_computes_off_market_one_day_monthly_and_quarterly_returns():
    close = pd.Series(range(1, 65), dtype=float)
    history = pd.DataFrame(
        {
            "open": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": 100_000,
        }
    )
    key = "NSE_EQ|ABC"
    result = compute_stage2_features(
        [{"instrument_key": key, "symbol": "ABC", "segment": "NSE_EQ"}],
        {
            key: {
                "last_price": float(history.iloc[-1]["close"]),
                "change_pct": 0.0,
            }
        },
        {key: history},
    ).iloc[0]
    closes = history["close"].tolist()

    assert result["return_1d_pct"] == (closes[-1] - closes[-2]) / closes[-2] * 100
    assert result["return_1m_pct"] == (closes[-1] - closes[-22]) / closes[-22] * 100
    assert result["return_3m_pct"] == (closes[-1] - closes[-64]) / closes[-64] * 100
    assert result["row_payload"]["features"]["return_3m_pct"] == result["return_3m_pct"]


def test_enrichment_reader_chunks_and_merges_using_instrument_isin_and_listing(monkeypatch):
    rows = [
        {
            "instrument_key": f"NSE_EQ|S{index:04}",
            "enrichment_json": json.dumps({"instrument_key": f"NSE_EQ|S{index:04}"}),
            "fetched_at": 1_800_000_000 + index,
        }
        for index in range(2001)
    ]
    monkeypatch.setattr(stage_cache, "turso_is_configured", lambda: True)
    with (
        patch.object(stage_cache, "_ensure_table"),
        patch.object(
            stage_cache,
            "execute_turso_query",
            side_effect=[rows[:1000], rows[1000:2000], rows[2000:]],
        ) as query,
    ):
        records = stage_cache.read_equity_stock_enrichment_records()

    assert len(records) == 2001
    assert query.call_count == 3
    for call, offset in zip(query.call_args_list, (0, 1000, 2000)):
        statement, arguments = call.args
        assert "JOIN" not in statement.upper()
        assert "FROM equity_stock_enrichment" in statement
        assert "LIMIT 1000 OFFSET ?" in statement
        assert arguments == (offset,)

    features = [
        {
            "instrument_key": "NSE_EQ|KEY",
            "ticker": "KEY",
            "exchange": "NSE",
            "row_payload": {"instrument": {"isin": "INKEY"}},
        },
        {
            "instrument_key": "NSE_EQ|ISIN",
            "ticker": "ISIN",
            "exchange": "NSE",
            "row_payload": {"instrument": {"isin": "INISIN"}},
        },
        {
            "instrument_key": "BSE_EQ|LIST",
            "ticker": "LIST.BO",
            "exchange": "BSE",
            "row_payload": {"instrument": {"segment": "BSE_EQ"}},
        },
    ]
    enrichment_records = [
        {
            "enrichment_key": "key",
            "enrichment": {"instrument_key": "NSE_EQ|KEY", "source": "instrument"},
            "fetched_at": 10,
        },
        {
            "enrichment_key": "isin",
            "enrichment": {"isin": "INISIN", "source": "isin"},
            "fetched_at": 11,
        },
        {
            "enrichment_key": "listing",
            "enrichment": {
                "symbol": "LIST.BO",
                "exchange": "BSE",
                "source": "listing",
            },
            "fetched_at": 12,
        },
    ]
    mapped = stage_cache.merge_equity_stock_enrichment(features, enrichment_records)
    assert [row["row_payload"]["enrichment"]["source"] for row in mapped] == [
        "instrument",
        "isin",
        "listing",
    ]
    assert [row["enrichment_updated_at"] for row in mapped] == [10, 11, 12]


def test_history_and_fundamentals_backfill_preserves_missing_scores_as_null(monkeypatch):
    key = "NSE_EQ|ABC"
    candles = [{"close": close} for close in range(1, 65)]
    monkeypatch.setattr(stage_cache, "turso_is_configured", lambda: True)

    def query(statement, arguments=()):
        if "daily_equity_history" in statement:
            return [{"instrument_key": key, "candles_json": json.dumps(candles)}]
        if "equity_fundamentals" in statement:
            return [
                {
                    "symbol": "ABC",
                    "data_json": json.dumps(
                        {"piotroski_f_score": 8, "altman_z_score": 3.2}
                    ),
                }
            ]
        raise AssertionError(f"Unexpected query: {statement}")

    with (
        patch.object(stage_cache, "_ensure_auxiliary_table"),
        patch.object(stage_cache, "execute_turso_query", side_effect=query),
    ):
        result = stage_cache.backfill_equity_scanner_feature_data(
            [
                {
                    "instrument_key": key,
                    "ticker": "ABC",
                    "change_pct": 0.0,
                    "piotroski_f": None,
                    "altman_z": None,
                    "row_payload": {
                        "quote": {"last_price": 64},
                        "features": {},
                        "fundamentals": {
                            "piotroski_f_score": None,
                            "altman_z_score": None,
                        },
                    },
                }
            ]
        )[0]

    assert result["return_1d_pct"] == (64 - 63) / 63 * 100
    assert result["return_1m_pct"] == (64 - 43) / 43 * 100
    assert result["return_3m_pct"] == (64 - 1) / 1 * 100
    assert result["piotroski_f"] == 8
    assert result["altman_z"] == 3.2
    assert result["row_payload"]["fundamentals"]["piotroski_f_score"] == 8
    assert result["row_payload"]["fundamentals"]["altman_z_score"] == 3.2


def test_backfill_preserves_published_returns_when_cached_history_is_insufficient():
    key = "NSE_EQ|ABC"

    def query(statement, arguments=()):
        if "daily_equity_history" in statement:
            return [
                {
                    "instrument_key": key,
                    "candles_json": json.dumps([{"close": 63}]),
                }
            ]
        if "equity_fundamentals" in statement:
            return []
        raise AssertionError(f"Unexpected query: {statement}")

    with (
        patch.object(stage_cache, "turso_is_configured", return_value=True),
        patch.object(stage_cache, "_ensure_auxiliary_table"),
        patch.object(stage_cache, "execute_turso_query", side_effect=query),
    ):
        result = stage_cache.backfill_equity_scanner_feature_data(
            [
                {
                    "instrument_key": key,
                    "ticker": "ABC",
                    "change_pct": 0.0,
                    "return_1d_pct": 0.0,
                    "return_1m_pct": 4.5,
                    "return_3m_pct": -2.0,
                    "row_payload": {
                        "quote": {"last_price": 64},
                        "features": {
                            "return_1d_pct": 1.25,
                            "return_1m_pct": 4.5,
                            "return_3m_pct": -2.0,
                        },
                    },
                }
            ]
        )[0]

    assert result["return_1d_pct"] == 1.25
    assert result["return_1m_pct"] == 4.5
    assert result["return_3m_pct"] == -2.0
    assert result["row_payload"]["features"]["return_1m_pct"] == 4.5
    assert result["row_payload"]["features"]["return_3m_pct"] == -2.0


def test_signal_mapping_uses_positive_checks_horizon_and_jev_gates():
    assert map_jev_signal(15, 0.5, "LONG-TERM", True) == "STRONG BUY"
    assert map_jev_signal(14, 1.19, "SHORT + LONG", True) == "BUY"
    assert map_jev_signal(14, 1.2, "SHORT + LONG", True) == "STRONG BUY"
    assert map_jev_signal(12, 0.5, "SHORT-TERM", True) == "BUY"
    assert map_jev_signal(11, 0.5, "SHORT-TERM", True) == "WATCH"
    assert map_jev_signal(8, 0.5, "LONG-TERM", True) == "WATCH"
    assert map_jev_signal(7, 2.0, "SHORT + LONG", True) == "REJECTED"
    assert map_jev_signal(22, 2.0, "REJECT", True) == "REJECTED"
    assert map_jev_signal(22, 2.0, "SHORT + LONG", False) == "REJECTED"


def test_fundamental_grade_is_null_safe_and_gate_why_is_specific():
    assert fundamental_grade_label(None, None) == "—"
    assert fundamental_grade_label(7, 4.2) == "F7 • Z4.2"
    assert fundamental_grade_label(None, 2.64) == "F— • Z2.6"

    config = GatekeeperConfig()
    assert gate_why_reason(
        {"horizon_tag": "REJECT"}, config, "REJECTED", False
    ) == "Horizon REJECT"
    assert gate_why_reason(
        {"positive_checks": 7, "horizon_tag": "SHORT-TERM"},
        config,
        "REJECTED",
        False,
    ) == "Tech < 7/22"
    assert gate_why_reason(
        {
            "ltp": 25,
            "spread_pct": 0.2,
            "volume": 60_000,
            "adx_14": 20,
            "choppiness_14": 55,
            "piotroski_f": 7,
            "altman_z": 4.2,
            "history_bars": 60,
            "positive_checks": 14,
            "rel_volume": 0.45,
            "horizon_tag": "SHORT + LONG",
        },
        config,
        "BUY",
        True,
    ) == "Low Rel Vol (0.45x)"
    assert gate_why_reason(
        {
            "ltp": 25,
            "spread_pct": 0.2,
            "volume": 60_000,
            "adx_14": 20,
            "choppiness_14": 55,
            "piotroski_f": 3,
            "altman_z": 4.2,
            "history_bars": 60,
            "positive_checks": 12,
            "horizon_tag": "SHORT-TERM",
        },
        config,
        "REJECTED",
        False,
    ) == "Weak Fund. (F3)"


def test_jev_rules_reject_hard_horizon_and_low_positive_check_rows():
    frame = pd.DataFrame(
        {
            "instrument_key": ["NSE_EQ|LOW", "NSE_EQ|HORIZON", "NSE_EQ|PASS"],
            "ltp": [25.0, 25.0, 25.0],
            "spread_pct": [0.2, 0.2, 0.2],
            "volume": [60_000, 60_000, 60_000],
            "adx_14": [20.0, 20.0, 20.0],
            "choppiness_14": [55.0, 55.0, 55.0],
            "history_bars": [60, 60, 60],
            "positive_checks": [7, 15, 15],
            "rel_volume": [2.0, 2.0, 2.0],
            "horizon_tag": ["SHORT + LONG", "REJECT", "SHORT + LONG"],
            "piotroski_f": [None, None, 7],
            "altman_z": [None, None, 4.2],
        }
    )
    config = {
        name: False if name.startswith("enable_") else getattr(GatekeeperConfig(), name)
        for name in GatekeeperConfig.__dataclass_fields__
    }

    result = apply_jev_gatekeeper_rules(frame, config)

    assert result["instrument_key"].tolist() == ["NSE_EQ|PASS"]
    assert result["signal"].tolist() == ["STRONG BUY"]
    assert result["verdict"].tolist() == ["STRONG BUY"]
    assert result["fund_grade_label"].tolist() == ["F7 • Z4.2"]
    assert result["gate_why_reason"].tolist() == ["All Gates Passed"]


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


def test_missing_spread_gate_is_skipped_when_at_least_95_percent_are_null():
    frame = pd.DataFrame(
        {
            "instrument_key": [f"NSE_EQ|S{index}" for index in range(20)],
            "ltp": [25.0] * 20,
            "spread_pct": [0.2] + [None] * 19,
            "volume": [60_000] * 20,
            "adx_14": [20.0] * 20,
            "choppiness_14": [55.0] * 20,
            "history_bars": [100] * 20,
            "is_locked": [False] * 20,
        }
    )
    config = {
        name: False if name.startswith("enable_") else getattr(GatekeeperConfig(), name)
        for name in GatekeeperConfig.__dataclass_fields__
    }
    config["enable_max_spread_pct"] = True

    at_market_hours = apply_jev_gatekeeper_rules(
        frame, config, "2026-03-16T08:30:00+05:30"
    )
    after_market_hours = apply_jev_gatekeeper_rules(
        frame, config, "2026-03-16T10:00:00+05:30"
    )

    expected = frame["instrument_key"].tolist()
    assert at_market_hours["instrument_key"].tolist() == expected
    assert after_market_hours["instrument_key"].tolist() == expected
    assert at_market_hours.attrs["spread_gate_skipped"] is True
    assert after_market_hours.attrs["spread_gate_skipped"] is True


def test_missing_spread_gate_is_skipped_for_2791_null_spread_rows_when_enabled():
    row_count = 2791
    frame = pd.DataFrame(
        {
            "instrument_key": [f"NSE_EQ|S{index}" for index in range(row_count)],
            "ltp": [25.0] * row_count,
            "spread_pct": [None] * row_count,
            "volume": [60_000] * row_count,
            "adx_14": [20.0] * row_count,
            "choppiness_14": [55.0] * row_count,
            "positive_checks": [15] * row_count,
            "horizon_tag": ["SHORT + LONG"] * row_count,
            "history_bars": [100] * row_count,
            "is_locked": [False] * row_count,
        }
    )
    config = {
        name: False if name.startswith("enable_") else getattr(GatekeeperConfig(), name)
        for name in GatekeeperConfig.__dataclass_fields__
    }
    config["enable_max_spread_pct"] = True

    filtered = apply_jev_gatekeeper_rules(frame, config)

    assert len(filtered) == row_count
    assert filtered["instrument_key"].tolist() == frame["instrument_key"].tolist()
    assert filtered.attrs["spread_gate_skipped"] is True


def test_missing_spread_gate_is_not_skipped_below_95_percent():
    frame = pd.DataFrame(
        {
            "instrument_key": [f"NSE_EQ|S{index}" for index in range(20)],
            "ltp": [25.0] * 20,
            "spread_pct": [0.2, 0.3] + [None] * 18,
            "volume": [60_000] * 20,
            "adx_14": [20.0] * 20,
            "choppiness_14": [55.0] * 20,
            "history_bars": [100] * 20,
            "is_locked": [False] * 20,
        }
    )
    config = {
        name: False if name.startswith("enable_") else getattr(GatekeeperConfig(), name)
        for name in GatekeeperConfig.__dataclass_fields__
    }
    config["enable_max_spread_pct"] = True

    filtered = apply_jev_gatekeeper_rules(frame, config)

    assert filtered["instrument_key"].tolist() == ["NSE_EQ|S0", "NSE_EQ|S1"]
    assert filtered.attrs["spread_gate_skipped"] is False


def test_scanner_feature_snapshots_keep_two_batches_in_memory(monkeypatch):
    monkeypatch.setattr(stage_cache, "turso_is_configured", lambda: False)
    stage_cache._MEMORY_SCANNER_FEATURES.clear()
    row = {
        "instrument_key": "NSE_EQ|ABC",
        "ticker": "ABC",
        "exchange": "NSE",
        "return_1m_pct": 12.5,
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
    assert stage_cache.read_equity_scanner_features(meta["active_batch_id"])[0][
        "return_1m_pct"
    ] == 12.5
    assert stage_cache.read_equity_scanner_features(
        meta["active_batch_id"], instrument_keys=["NSE_EQ|OTHER"]
    ) == []
