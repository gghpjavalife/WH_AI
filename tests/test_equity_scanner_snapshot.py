import asyncio
import json
from datetime import datetime, timezone

from services import stage_cache
from services import stage0_bootstrap
from services import stage3_lazy_enrichment as stage3
from services.stage2_feature_gatekeeper import run_stage2_batch


def test_snapshot_adapter_publishes_features_before_advancing_meta(monkeypatch):
    calls = []
    monkeypatch.setattr(stage_cache, "turso_is_configured", lambda: True)
    monkeypatch.setattr(
        stage_cache,
        "execute_turso_query",
        lambda sql, arguments=(): calls.append((sql, arguments))
        or (
            [{"row_count": 1}]
            if "SELECT COUNT(*) AS row_count" in sql
            else []
        ),
    )

    published = stage_cache.publish_equity_scanner_snapshot(
        "batch-2",
        [
            {
                "instrument_key": "NSE_EQ|ABC",
                "symbol": "ABC",
                "exchange": "NSE",
                "payload": {
                    "Price": None,
                    "is_fno": None,
                    "features": {"return_1m_pct": 8.75},
                },
            }
        ],
        1_798_000_000.0,
    )

    assert published
    meta_pointer = next(
        index
        for index, (sql, _arguments) in enumerate(calls)
        if "INSERT INTO equity_scanner_meta" in sql
    )
    feature_insert = next(
        index
        for index, (sql, _arguments) in enumerate(calls)
        if "INSERT INTO equity_scanner_features(" in sql and "json_each(?)" in sql
    )
    assert feature_insert < meta_pointer
    encoded_rows = calls[feature_insert][1][0]
    feature_row = json.loads(encoded_rows)[0]
    assert feature_row["return_1m_pct"] == 8.75
    assert json.loads(feature_row["row_payload_json"])["features"][
        "return_1m_pct"
    ] == 8.75


def test_snapshot_reader_adapts_the_active_feature_batch(monkeypatch):
    monkeypatch.setattr(
        stage_cache,
        "read_equity_scanner_meta",
        lambda _universe: {
            "active_batch_id": "batch-1",
            "published_at": datetime(
                2026, 10, 5, 5, 0, tzinfo=timezone.utc
            ).timestamp(),
            "total_symbols": 1,
        },
    )
    monkeypatch.setattr(
        stage_cache,
        "read_equity_scanner_features",
        lambda *_args, **_kwargs: [
            {
                "instrument_key": "NSE_EQ|ABC",
                "ticker": "ABC",
                "exchange": "NSE",
                "row_payload": {"quote": {"Price": None}, "is_fno": None},
            }
        ],
    )

    snapshot = stage_cache.read_equity_scanner_snapshot()

    assert snapshot is not None
    assert snapshot["batch_id"] == "batch-1"
    assert snapshot["published_at"] == datetime(
        2026, 10, 5, 5, 0, tzinfo=timezone.utc
    ).timestamp()
    assert snapshot["rows"][0]["payload"]["quote"] == {"Price": None}
    assert snapshot["rows"][0]["payload"]["is_fno"] is None


def test_snapshot_reader_rejects_an_incomplete_active_feature_batch(monkeypatch):
    monkeypatch.setattr(
        stage_cache,
        "read_equity_scanner_meta",
        lambda _universe: {
            "active_batch_id": "batch-incomplete",
            "published_at": 1_798_000_000.0,
            "total_symbols": 2,
        },
    )
    monkeypatch.setattr(
        stage_cache,
        "read_equity_scanner_features",
        lambda *_args, **_kwargs: [
            {
                "instrument_key": "NSE_EQ|ABC",
                "ticker": "ABC",
                "exchange": "NSE",
                "row_payload": {"quote": {"last_price": 120}},
            }
        ],
    )

    snapshot = stage_cache.read_equity_scanner_snapshot()

    assert snapshot is None


def test_known_non_fno_listing_skips_the_options_request(monkeypatch):
    options_calls = []
    monkeypatch.setattr(
        stage3,
        "fetch_upstox_option_context",
        lambda *_args, **_kwargs: options_calls.append(True),
    )
    monkeypatch.setattr(
        stage3,
        "_fetch_yahoo_news_and_consensus_sync",
        lambda _ticker: {"status": "UNAVAILABLE", "recent_headlines": []},
    )

    result = asyncio.run(
        stage3.fetch_single_stock_enrichment(
            "NSE_EQ|ABC",
            "ABC",
            "token",
            is_fno_eligible=False,
        )
    )

    assert not options_calls
    assert result["derivatives"] == {
        "is_fno_eligible": False,
        "status": "NOT_FNO",
    }


def test_stage0_fno_tag_update_keeps_unobserved_eligibility_unknown(monkeypatch):
    snapshot = {
        "updated_at": 1_798_000_000.0,
        "universe": [
            {"instrument_key": "NSE_EQ|ABC", "is_fno": None},
            {"instrument_key": "BSE_EQ|XYZ", "is_fno": None},
        ],
    }
    saved = []
    monkeypatch.setattr(stage0_bootstrap, "read_stage0_cache", lambda: snapshot)
    monkeypatch.setattr(
        stage0_bootstrap,
        "_write_record",
        lambda *_args: saved.append(_args),
    )

    stage0_bootstrap.save_stage0_fno_tags(
        {"NSE_EQ|ABC": False, "BSE_EQ|XYZ": None}
    )

    assert snapshot["universe"][0]["is_fno"] is False
    assert snapshot["universe"][1]["is_fno"] is None
    assert saved[0][0] == "bootstrap:market_data"


def test_stage2_scanner_mode_keeps_both_exchange_listings():
    result = run_stage2_batch(
        [
            {
                "symbol": "ABC",
                "segment": "NSE_EQ",
                "instrument_type": "EQ",
                "instrument_key": "NSE_EQ|ABC",
                "isin": "INABC",
            },
            {
                "symbol": "ABC.BO",
                "segment": "BSE_EQ",
                "instrument_type": "EQ",
                "instrument_key": "BSE_EQ|ABC",
                "isin": "INABC",
            },
        ],
        {},
        {},
        max_instruments=2,
        min_avg_turnover_inr=0,
        deduplicate_issuers=False,
    )

    assert result.liquid_instrument_keys == ["NSE_EQ|ABC", "BSE_EQ|ABC"]
