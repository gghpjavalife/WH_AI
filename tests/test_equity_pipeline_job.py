from types import SimpleNamespace

import pytest

from services import equity_pipeline_job as job
from services import equity_enrichment_job as enrichment_job
from services import stage0_bootstrap


def test_database_preflight_requires_turso(monkeypatch):
    monkeypatch.setattr(job, "turso_is_configured", lambda: False)

    with pytest.raises(RuntimeError, match="TURSO_PRIMARY_DB_URL"):
        job._database_preflight()


def test_daily_pipeline_universe_includes_all_nse_and_bse_listings(monkeypatch):
    snapshot = {
        "universe": [
            {
                "symbol": "NSECO",
                "segment": "NSE_EQ",
                "instrument_key": "NSE_EQ|NSECO",
            },
            {
                "symbol": "BSECO",
                "segment": "BSE_EQ",
                "instrument_key": "BSE_EQ|IN123",
            },
            {
                "symbol": "FUTURE",
                "segment": "NSE_FO",
                "instrument_key": "NSE_FO|FUTURE",
            },
        ]
    }
    monkeypatch.setattr(job, "read_stage0_cache", lambda: snapshot)
    monkeypatch.setattr(job, "stage0_cache_is_fresh", lambda _value: True)

    listings, returned_snapshot = job._load_all_equity_listings()

    assert returned_snapshot is snapshot
    assert [item["instrument_key"] for item in listings] == [
        "NSE_EQ|NSECO",
        "BSE_EQ|IN123",
    ]
    assert listings[1]["symbol"] == "BSECO.BO"


def test_scheduled_fundamentals_refresh_deduplicates_symbols(monkeypatch):
    fetched = []
    monkeypatch.setattr(stage0_bootstrap, "turso_is_configured", lambda: False)
    monkeypatch.setattr(stage0_bootstrap, "_read_record", lambda _key: None)
    monkeypatch.setattr(stage0_bootstrap, "_write_record", lambda *_args: None)
    monkeypatch.setattr(
        stage0_bootstrap,
        "_fetch_yahooquery_batch",
        lambda batch: fetched.extend(batch) or {},
    )
    monkeypatch.setattr(
        stage0_bootstrap, "_save_fundamentals_batch", lambda *_args: None
    )
    monkeypatch.setattr(
        stage0_bootstrap,
        "get_fundamental_snapshots",
        lambda symbols: {symbol: {} for symbol in symbols},
    )

    refreshed = stage0_bootstrap.refresh_fundamentals_for_symbols(
        ["abc", "XYZ", "abc"]
    )

    assert refreshed == 2
    assert fetched == [("ABC", None), ("XYZ", None)]


def test_run_pipeline_executes_stages_in_order(monkeypatch):
    events = []
    instruments = [
        {
            "symbol": "ABC",
            "segment": "NSE_EQ",
            "instrument_key": "NSE_EQ|ABC",
        }
    ]
    decision = SimpleNamespace(passed=True, features={"rsi_14": 50})
    pulse = {"quotes": {"NSE_EQ|ABC": {"last_price": 100}}}

    monkeypatch.setattr(job, "_database_preflight", lambda: events.append("db"))
    monkeypatch.setattr(job, "turso_is_configured", lambda: False)
    monkeypatch.setattr(job, "configured_value", lambda *_args: "test-token")
    monkeypatch.setattr(
        job,
        "refresh_fundamentals_for_symbols",
        lambda _symbols: events.append("fundamentals") or 1,
    )
    monkeypatch.setattr(
        job,
        "_load_all_equity_listings",
        lambda: events.append("stage0") or (instruments, {"macro": {}}),
    )
    monkeypatch.setattr(
        job,
        "_stage1",
        lambda *_args: events.append("stage1") or pulse,
    )
    monkeypatch.setattr(
        job,
        "sync_daily_history_sync",
        lambda *_args: events.append("history")
        or {"synced": 1, "skipped": 0},
    )
    monkeypatch.setattr(
        job,
        "_stage2",
        lambda *_args: events.append("stage2") or [decision],
    )
    monkeypatch.setattr(
        job,
        "_stage3",
        lambda *_args: events.append("stage3") or ({"NSE_EQ|ABC": {}}, {}),
    )
    monkeypatch.setattr(job, "_nifty_market_regime", lambda _snapshot: {})

    job.run_pipeline()

    assert events == [
        "db",
        "stage0",
        "fundamentals",
        "stage1",
        "history",
        "stage2",
        "stage3",
    ]


def test_weekly_enrichment_loads_all_nse_and_bse_listings(monkeypatch):
    monkeypatch.setattr(enrichment_job, "_database_preflight", lambda: None)
    monkeypatch.setattr(enrichment_job, "turso_is_configured", lambda: False)
    monkeypatch.setattr(
        enrichment_job, "configured_value", lambda *_args: "test-token"
    )
    monkeypatch.setattr(
        enrichment_job,
        "_load_universe",
        lambda: [
            {
                "symbol": "NSECO",
                "segment": "NSE_EQ",
                "instrument_key": "NSE_EQ|NSECO",
            },
            {
                "symbol": "BSECO",
                "segment": "BSE_EQ",
                "instrument_key": "BSE_EQ|IN123",
            },
        ],
    )
    refreshed = []
    monkeypatch.setattr(
        enrichment_job,
        "_refresh_listing",
        lambda instrument, _token: refreshed.append(instrument["instrument_key"])
        or (instrument["symbol"], "LIVE_API"),
    )

    assert enrichment_job.run_weekly_enrichment() == (2, 2)
    assert set(refreshed) == {"NSE_EQ|NSECO", "BSE_EQ|IN123"}


def test_weekly_enrichment_reads_nse_and_bse_from_full_stage0_master(monkeypatch):
    snapshot = {
        "universe": [
            {
                "symbol": "NSECO",
                "segment": "NSE_EQ",
                "instrument_key": "NSE_EQ|NSECO",
            },
            {
                "symbol": "BSECO",
                "segment": "BSE_EQ",
                "instrument_key": "BSE_EQ|IN123",
            },
            {
                "symbol": "FUTURE",
                "segment": "NSE_FO",
                "instrument_key": "NSE_FO|FUTURE",
            },
        ]
    }
    monkeypatch.setattr(enrichment_job, "read_stage0_cache", lambda: snapshot)
    monkeypatch.setattr(enrichment_job, "stage0_cache_is_fresh", lambda _value: True)

    listings = enrichment_job._load_universe()

    assert [item["instrument_key"] for item in listings] == [
        "NSE_EQ|NSECO",
        "BSE_EQ|IN123",
    ]
    assert listings[1]["symbol"] == "BSECO.BO"
