import asyncio
import json
from datetime import datetime, timezone

from services import stage_cache
from services import stage0_bootstrap
from services import stage3_lazy_enrichment as stage3
from services.stage2_feature_gatekeeper import run_stage2_batch


def test_snapshot_rows_are_written_before_atomic_active_pointer_and_retained(
    monkeypatch,
):
    calls = []
    monkeypatch.setattr(stage_cache, "turso_is_configured", lambda: True)
    monkeypatch.setattr(stage_cache, "_ensure_auxiliary_table", lambda _name: None)
    monkeypatch.setattr(
        stage_cache,
        "execute_turso_query",
        lambda sql, arguments=(): calls.append((sql, arguments)) or [],
    )

    published = stage_cache.publish_equity_scanner_snapshot(
        "batch-2",
        [
            {
                "instrument_key": "NSE_EQ|ABC",
                "symbol": "ABC",
                "exchange": "NSE",
                "payload": {"Price": None, "is_fno": None},
            }
        ],
        1_798_000_000.0,
    )

    assert published
    active_pointer = next(
        index
        for index, (sql, _arguments) in enumerate(calls)
        if "INSERT INTO equity_scanner_active" in sql
    )
    row_insert = next(
        index
        for index, (sql, _arguments) in enumerate(calls)
        if "json_each(?)" in sql
    )
    assert row_insert < active_pointer
    assert any("LIMIT 2" in sql for sql, _arguments in calls)
    encoded_rows = calls[row_insert][1][1]
    assert json.loads(encoded_rows)[0]["payload"] == {
        "Price": None,
        "is_fno": None,
    }


def test_snapshot_reader_returns_epoch_timestamps_and_unknown_values(monkeypatch):
    monkeypatch.setattr(stage_cache, "turso_is_configured", lambda: True)
    monkeypatch.setattr(stage_cache, "_ensure_auxiliary_table", lambda _name: None)

    def query(sql, _arguments=()):
        if "FROM equity_scanner_active" in sql:
            return [
                {
                    "batch_id": "batch-1",
                    "published_at": "2026-10-05 10:30:00.000+05:30",
                    "row_count": 1,
                }
            ]
        return [
            {
                "instrument_key": "NSE_EQ|ABC",
                "symbol": "ABC",
                "exchange": "NSE",
                "payload_json": '{"Price":null,"is_fno":null}',
            }
        ]

    monkeypatch.setattr(stage_cache, "execute_turso_query", query)

    snapshot = stage_cache.read_equity_scanner_snapshot()

    assert snapshot is not None
    assert snapshot["batch_id"] == "batch-1"
    assert snapshot["published_at"] == datetime(
        2026, 10, 5, 5, 0, tzinfo=timezone.utc
    ).timestamp()
    assert snapshot["rows"][0]["payload"] == {"Price": None, "is_fno": None}


def test_snapshot_reader_falls_back_when_active_batch_is_incomplete(monkeypatch):
    monkeypatch.setattr(stage_cache, "turso_is_configured", lambda: True)
    monkeypatch.setattr(stage_cache, "_ensure_auxiliary_table", lambda _name: None)

    def query(sql, _arguments=()):
        if "FROM equity_scanner_active" in sql:
            return [
                {
                    "batch_id": "batch-incomplete",
                    "published_at": "2026-10-06 10:30:00.000+05:30",
                    "row_count": 2,
                }
            ]
        if "FROM equity_scanner_batches" in sql:
            return [
                {
                    "batch_id": "batch-previous",
                    "created_at": "2026-10-05 10:30:00.000+05:30",
                    "row_count": 1,
                }
            ]
        return [
            {
                "instrument_key": "NSE_EQ|ABC",
                "symbol": "ABC",
                "exchange": "NSE",
                "payload_json": '{"Price":120}',
            }
        ]

    monkeypatch.setattr(stage_cache, "execute_turso_query", query)

    snapshot = stage_cache.read_equity_scanner_snapshot()

    assert snapshot is not None
    assert snapshot["batch_id"] == "batch-previous"
    assert snapshot["row_count"] == 1
    assert len(snapshot["rows"]) == 1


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
