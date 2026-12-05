from types import SimpleNamespace

import pandas as pd
import pytest

from services import equity_pipeline_job as job
from services import equity_enrichment_job as enrichment_job
from services import pipeline_jobs as scanner_jobs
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
        ],
        "updated_at": 1,
    }
    monkeypatch.setattr(job, "read_stage0_cache", lambda: snapshot)
    monkeypatch.setattr(
        job,
        "request_stage0_refresh",
        lambda **_kwargs: pytest.fail("A nonempty persisted catalog must be used"),
    )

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
    monkeypatch.setattr(
        enrichment_job,
        "request_stage0_refresh",
        lambda **_kwargs: pytest.fail("A nonempty persisted catalog must be used"),
    )

    listings = enrichment_job._load_universe()

    assert [item["instrument_key"] for item in listings] == [
        "NSE_EQ|NSECO",
        "BSE_EQ|IN123",
    ]
    assert listings[1]["symbol"] == "BSECO.BO"


def test_full_universe_job_uses_old_turso_catalog_without_stage0_refresh(monkeypatch):
    snapshot = {
        "universe": [
            {
                "symbol": "ABC",
                "segment": "NSE_EQ",
                "instrument_key": "NSE_EQ|ABC",
            }
        ],
        "macro": {},
        "updated_at": 1,
    }
    batch_ids = []
    feature_rows = [
        {
            "instrument_key": "NSE_EQ|ABC",
            "ticker": "ABC",
            "stage2_passed": True,
            "history_bars": 50,
        }
    ]
    monkeypatch.setattr(scanner_jobs, "turso_is_configured", lambda: True)
    monkeypatch.setattr(scanner_jobs, "acquire_pipeline_job", lambda *_args: True)
    monkeypatch.setattr(scanner_jobs, "finish_pipeline_job", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(scanner_jobs, "read_stage0_cache", lambda: snapshot)
    monkeypatch.setattr(
        scanner_jobs,
        "request_stage0_refresh",
        lambda **_kwargs: pytest.fail("A nonempty persisted catalog must be used"),
    )
    monkeypatch.setattr(scanner_jobs, "configured_value", lambda *_args: "test-token")
    monkeypatch.setattr(
        scanner_jobs,
        "get_stage1_pulse_cached",
        lambda **kwargs: (
            {"quotes": {"NSE_EQ|ABC": {"last_price": 123}}}
            if kwargs.get("force_refresh") is True
            else pytest.fail("Scheduled Stage 1 must refresh on its cadence")
        ),
    )
    monkeypatch.setattr(scanner_jobs, "read_daily_equity_histories", lambda _keys: {})
    monkeypatch.setattr(scanner_jobs, "get_fundamental_snapshots", lambda _symbols: {})
    monkeypatch.setattr(
        scanner_jobs,
        "load_cached_stage3_enrichment",
        lambda *_args: {
            "NSE_EQ|ABC": {
                "options": {"pcr_oi": 1.2},
                "analyst_outlook": {"rating": "BUY"},
                "news_summary": "embedded latest",
            }
        },
    )
    monkeypatch.setattr(
        scanner_jobs,
        "compute_stage2_features",
        lambda *_args, **_kwargs: pd.DataFrame.from_records(feature_rows),
    )
    published_rows = []
    monkeypatch.setattr(
        scanner_jobs,
        "publish_equity_scanner_features",
        lambda batch_id, _universe, rows, *_args: (
            batch_ids.append(batch_id),
            published_rows.extend(rows),
            True,
        )[-1],
    )
    monkeypatch.setattr(
        scanner_jobs,
        "read_equity_scanner_meta",
        lambda _universe: {"active_batch_id": batch_ids[-1]},
    )
    monkeypatch.setattr(
        scanner_jobs,
        "read_equity_scanner_features",
        lambda _batch, _universe: feature_rows,
    )

    batch_id = scanner_jobs.execute_full_universe_stage1_stage2_job()

    assert batch_id == batch_ids[0]
    assert published_rows[0]["row_payload"]["enrichment"]["news_summary"] == "embedded latest"
