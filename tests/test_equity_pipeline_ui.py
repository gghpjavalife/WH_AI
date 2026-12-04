from __future__ import annotations

from concurrent.futures import Future
from queue import Queue
from threading import Lock
from types import SimpleNamespace
import time
from unittest.mock import patch

import pytest
import pandas as pd
from streamlit.testing.v1 import AppTest

from features.equities import pipeline


_UNIVERSE = [
    {
        "symbol": "ABC",
        "trading_symbol": "ABC",
        "name": "ABC Limited",
        "isin": "INABC",
        "segment": "NSE_EQ",
        "instrument_type": "EQ",
        "instrument_key": "NSE_EQ|ABC",
    }
]
_APP = """
from features.equities.scanner import render_market_scanner
render_market_scanner(broker_connected=False, scope="Equities", symbols=["ABC"])
"""


def test_pipeline_controls_and_results_table_render_before_data_is_loaded():
    app = AppTest.from_string(_APP)
    app.session_state["equities_jev_v3_enabled_min_last_price"] = False
    with (
        patch.object(pipeline, "read_equity_scanner_meta", return_value=None),
        patch.object(
            pipeline,
            "read_stage0_cache",
            return_value={"universe": _UNIVERSE, "macro": {}, "updated_at": 1},
        ),
        patch(
            "features.equities.scan_table.show_scan_table"
        ) as show_table,
        patch.object(pipeline._PIPELINE_EXECUTOR, "submit", return_value=Future()),
    ):
        app.run(timeout=10)

    assert not app.exception
    assert app.selectbox[0].value == "Select stocks to scan"
    labels = [button.label for button in app.button]
    stage_labels = [
        next(label for label in labels if stage in label)
        for stage in (
            "Universe",
            "Live pulse",
            "Technical screen",
            "Enrichment",
            "AI thesis",
        )
    ]
    assert all("0/0" in label for label in stage_labels)
    assert "0/0" in stage_labels[3]
    assert "0/0" in stage_labels[4]
    assert not any("Stage 0" in label for label in stage_labels)
    assert not any("Custom hover details" in label for label in labels)
    assert all("/" in label for label in stage_labels)
    assert len(app.toggle) == 8
    assert all(control.value for control in app.toggle)
    info_labels = [
        item.value
        for item in app.markdown
        if 'class="jev-rule-label"' in item.value
    ]
    assert len(info_labels) == 9
    assert all('title="' in item and 'aria-label="Info:' in item for item in info_labels)
    assert any("bid/ask spread exceeds this percentage" in item for item in info_labels)
    assert any("not a Jev rejection rule" in item for item in info_labels)
    assert app.session_state["equities_jev_v3_enabled_min_last_price"] is False
    assert app.session_state["equities_jev_v5_enabled_min_last_price"] is True
    assert all("`" in label for label in stage_labels)
    assert not app.slider
    show_table.assert_called_once()
    payload, config = show_table.call_args.args
    assert payload == []
    assert config["showCart"] is False


def test_scanner_load_consumes_turso_snapshot_without_bootstrap_or_live_quotes():
    app = AppTest.from_string(_APP)
    snapshot = {
        "batch_id": "batch-1",
        "published_at": time.time(),
        "row_count": 1,
        "rows": [
            {
                "instrument_key": "NSE_EQ|ABC",
                "symbol": "ABC",
                "exchange": "NSE",
                "payload": {
                    "instrument": _UNIVERSE[0],
                    "quote": {
                        "last_price": 100,
                        "close": 99,
                        "volume": 100_000,
                        "bid_ask_spread_pct": None,
                    },
                    "features": {
                        "last_price": 100,
                        "sma_50": 95,
                        "sma_200": 90,
                        "adx_14": 25,
                        "choppiness_14": 50,
                        "rsi_14": 60,
                        "macd_hist": 1,
                    },
                    "fundamentals": {},
                    "enrichment": {
                        "derivatives": {
                            "is_fno_eligible": None,
                            "status": "UNAVAILABLE",
                        }
                    },
                },
            }
        ],
    }
    with (
        patch.object(pipeline, "read_equity_scanner_meta", return_value=None),
        patch.object(
            pipeline,
            "read_stage0_cache",
            return_value={
                "universe": _UNIVERSE,
                "macro": {},
                "updated_at": time.time(),
            },
        ),
        patch.object(pipeline, "read_equity_scanner_snapshot", return_value=snapshot),
        patch("features.equities.scan_table.show_scan_table") as show_table,
        patch.object(
            pipeline,
            "request_stage0_refresh",
            side_effect=AssertionError("scanner load must not refresh market data"),
        ),
        patch.object(pipeline, "_advance_automatic_stages") as advance_stages,
    ):
        app.run(timeout=10)
        assert not app.exception
        assert show_table.call_args.args[0] == []
        app.selectbox[0].select("Pick individual stocks").run(timeout=10)
        app.multiselect[0].select("ABC").run(timeout=10)

    assert not app.exception
    rows = show_table.call_args.args[0]
    assert [row["ticker"] for row in rows] == ["ABC"]
    assert any("no valid bid/ask spread" in item.value for item in app.warning)
    advance_stages.assert_called()


def test_scanner_reads_only_selected_listing_features():
    app = AppTest.from_string(_APP)
    with (
        patch.object(
            pipeline,
            "read_equity_scanner_meta",
            return_value={
                "active_batch_id": "selected-batch",
                "published_at": time.time(),
                "published_at_ist": "2026-12-03 19:00:00.000+05:30",
            },
        ),
        patch.object(
            pipeline,
            "read_stage0_cache",
            return_value={"universe": _UNIVERSE, "macro": {}, "updated_at": 1},
        ),
        patch.object(
            pipeline,
            "_cached_scanner_features",
            return_value=pd.DataFrame(),
        ) as read_features,
        patch("features.equities.scan_table.show_scan_table"),
    ):
        app.run(timeout=10)
        assert not app.exception
        read_features.assert_not_called()
        app.selectbox[0].select("Pick individual stocks").run(timeout=10)
        assert not app.exception
        read_features.assert_not_called()
        app.multiselect[0].select("ABC").run(timeout=10)

    assert not app.exception
    read_features.assert_called_once_with(
        "selected-batch", "ALL_NSE_BSE", ("NSE_EQ|ABC",)
    )


def test_snapshot_feature_adapter_restores_history_bars_from_payload():
    features = pd.DataFrame.from_records(
        [
            {
                "instrument_key": "NSE_EQ|ABC",
                "ticker": "ABC",
                "exchange": "NSE",
                "row_payload": {"history_bars": 84},
            }
        ]
    )

    snapshot = pipeline._scanner_snapshot_from_features(
        features, "batch-1", time.time()
    )

    assert snapshot["rows"][0]["payload"]["scanner_fields"]["history_bars"] == 84


def test_unusable_spread_count_treats_missing_and_negative_values_as_unknown():
    records = [
        {"spread_pct": 0.2},
        {"spread_pct": None, "quote": {"bid_ask_spread_pct": None}},
        {"spread_pct": -100},
        {"quote": {"bid_ask_spread_pct": 0.5}},
    ]

    assert pipeline._unusable_spread_count(records) == 2


def test_pipeline_table_keeps_all_technical_passes_for_bulk_and_individual_universes():
    rows = [
        {"Ticker": "AAA", "Investment_tag": "REJECT"},
        {"Ticker": "BBB", "Investment_tag": "SHORT-TERM"},
    ]
    state = {"stage2_all_rows": rows, "stage2_rows": rows}

    individual_rows = pipeline._visible_stage2_rows(
        state, "Pick individual stocks"
    )
    bulk_rows = pipeline._visible_stage2_rows(
        state, "All listed stocks (NSE + BSE)"
    )
    portfolio_rows = pipeline._visible_stage2_rows(state, "Portfolio holdings")

    assert [row["Ticker"] for row in individual_rows] == ["AAA", "BBB"]
    assert [row["Ticker"] for row in bulk_rows] == ["AAA", "BBB"]
    assert [row["Ticker"] for row in portfolio_rows] == ["AAA", "BBB"]


def test_jev_rule_edits_reuse_cached_features_without_indicator_recalculation():
    record = {
        "instrument_key": "NSE_EQ|ABC",
        "symbol": "ABC",
        "quote": {
            "last_price": 10,
            "volume": 100_000,
            "bid_ask_spread_pct": 0.1,
        },
        "features": {
            "last_price": 10,
            "sma_50": 9,
            "sma_200": 8,
            "adx_14": 25,
            "choppiness_14": 50,
        },
        "fundamentals": {},
    }
    initial = pipeline._evaluate_stage2_feature_records(
        [record], pipeline.GatekeeperConfig(), None
    )[0]
    changed = pipeline._evaluate_stage2_feature_records(
        [record],
        pipeline.GatekeeperConfig(enable_min_last_price=False),
        None,
    )[0]

    assert "PENNY_PRICE<20.0" in initial.reject_reasons
    assert changed.passed
    assert changed.features == record["features"]


def test_portfolio_fallback_rows_retain_holdings_without_screen_decisions():
    rows = pipeline._portfolio_fallback_rows(
        ["ABC", "MISSING"],
        _UNIVERSE,
        [],
    )

    assert [row["Ticker"] for row in rows] == ["ABC", "MISSING"]
    assert rows[0]["Instrument_key"] == "NSE_EQ|ABC"
    assert rows[1]["Instrument_key"] == ""
    assert [row["Recommendation"] for row in rows] == ["NOT RATED", "REJECTED"]
    assert "no matching exchange listing" in rows[1]["Reason"]
    assert "returned no decision" in rows[0]["Reason"]
    assert all("retained in the table" in row["Reason"] for row in rows)


def test_portfolio_universe_keeps_bse_and_unlisted_holdings():
    app = AppTest.from_string(_APP)
    app.session_state["equity_holdings"] = pd.DataFrame(
        {"Ticker": ["ABC.BO", "UNLISTED"]}
    )
    with (
        patch.object(
            pipeline,
            "read_stage0_cache",
            return_value={"universe": _UNIVERSE, "macro": {}, "updated_at": 1},
        ),
        patch("features.equities.scan_table.show_scan_table") as show_table,
        patch.object(pipeline, "_advance_automatic_stages"),
    ):
        app.run(timeout=10)
        app.selectbox[0].select("Portfolio holdings").run(timeout=10)

    assert not app.exception
    assert app.session_state["market_equities_scan_universe"] == "Portfolio holdings"
    payload, _config = show_table.call_args.args
    assert {row["ticker"] for row in payload} == {"ABC.BO", "UNLISTED"}


def test_stage2_screen_is_submitted_to_background_worker():
    state = pipeline._new_pipeline_state("universe")
    state["stage1_result"] = {
        "quotes": {"NSE_EQ|ABC": {"last_price": 123.0}}
    }
    future = Future()

    with patch.object(pipeline._STAGE2_EXECUTOR, "submit", return_value=future) as submit:
        pipeline._handle_stage2(state, _UNIVERSE)

    assert state["stage2_future"] is future
    assert state["statuses"][2] == "running"
    assert "background" in state["messages"][2]
    assert submit.call_args.args[0] is pipeline._stage2_batch_worker


def test_background_fundamentals_refresh_is_nonblocking_and_merges_new_values():
    state = pipeline._new_pipeline_state("universe")
    state["stage2_fundamentals_loaded"] = True
    state["stage2_fundamentals"] = {"OLD": {"summaryProfile": {"sector": "Energy"}}}
    state["stage2_fundamentals_checked_at"] = 0
    future = Future()

    with patch.object(pipeline, "prioritize_fundamentals") as prioritize, patch.object(
        pipeline._STAGE2_EXECUTOR, "submit", return_value=future
    ) as submit:
        pipeline._start_stage2_fundamentals_refresh(state, _UNIVERSE)

    prioritize.assert_called_once_with(["ABC"])
    assert state["stage2_fundamentals_priority_symbols"] == ("ABC",)
    assert state["stage2_fundamentals_future"] is future
    assert submit.call_args.args[0] is pipeline._refresh_stage2_fundamentals
    assert submit.call_args.args[1] == ["ABC"]
    future.set_result(
        {
            "changed": True,
            "fundamentals": {
                "OLD": {"summaryProfile": {"sector": "Energy"}},
                "ABC": {"financialData": {"totalRevenue": 42}},
            },
            "decisions": {},
        }
    )
    with patch.object(pipeline.st, "session_state", {}):
        pipeline._consume_stage2_fundamentals_future(state, _UNIVERSE)
    assert state["stage2_fundamentals"] == {
        "OLD": {"summaryProfile": {"sector": "Energy"}},
        "ABC": {"financialData": {"totalRevenue": 42}},
    }


def test_fundamental_refresh_rechecks_existing_screen_decisions():
    from services.stage2_feature_gatekeeper import GatekeeperDecision

    previous = GatekeeperDecision(
        instrument_key="NSE_EQ|ABC",
        symbol="ABC",
        passed=True,
        signal_tier="BUY",
        score=75,
        features={"last_price": 123.0},
    )
    refreshed_decision = GatekeeperDecision(
        instrument_key="NSE_EQ|ABC",
        symbol="ABC",
        passed=False,
        signal_tier="REJECTED",
        score=0,
        features={"last_price": 123.0},
    )
    snapshot = {"financialData": {"totalRevenue": 42}}

    with (
        patch.object(
            pipeline,
            "get_fundamental_snapshots",
            return_value={"ABC": snapshot},
        ),
        patch.object(
            pipeline,
            "evaluate_jev_gatekeeper",
            return_value=refreshed_decision,
        ) as evaluate,
    ):
        result = pipeline._refresh_stage2_fundamentals(
            ["ABC"],
            _UNIVERSE,
            {"NSE_EQ|ABC": {"last_price": 123.0}},
            {},
            {"NSE_EQ|ABC": previous},
            pipeline.GatekeeperConfig(),
            {"nifty_price": 100.0, "nifty_dma_200": 90.0},
        )

    assert result["changed"] is True
    assert result["fundamentals"]["ABC"] == snapshot
    assert result["decisions"]["NSE_EQ|ABC"] is refreshed_decision
    assert evaluate.call_args.args[4] == snapshot


def test_background_stage2_result_keeps_rejected_rows_and_fundamentals_visible():
    from services.stage2_feature_gatekeeper import GatekeeperDecision
    from features.equities.scanner import build_scan_table_payload

    state = pipeline._new_pipeline_state("universe")
    state["stage1_result"] = {
        "quotes": {"BSE_EQ|ABC": {"last_price": 123.0}}
    }
    state["gatekeeper_config"] = {}
    state["stage2_future"] = Future()
    decision = GatekeeperDecision(
        instrument_key="BSE_EQ|ABC",
        symbol="ABC.BO",
        passed=False,
        signal_tier="REJECTED",
        score=0,
        features={},
        reject_reasons=["Insufficient history"],
    )
    state["stage2_future"].set_result(
        {
            "decisions": [decision],
            "fundamentals": {
                "ABC.BO": {
                    "financialData": {"totalRevenue": 987654321},
                    "summaryProfile": {"sector": "Industrials"},
                }
            },
            "db_timestamp": None,
        }
    )
    bse_instrument = {
        **_UNIVERSE[0],
        "symbol": "ABC.BO",
        "segment": "BSE_EQ",
        "instrument_key": "BSE_EQ|ABC",
    }

    with patch.object(pipeline.st, "session_state", {}):
        pipeline._consume_stage2_future(state, [bse_instrument])

    assert state["stage2_rows"] == []
    assert [row["Ticker"] for row in state["stage2_all_rows"]] == ["ABC.BO"]
    assert state["stage2_all_rows"][0]["Recommendation"] == "REJECTED"
    details = pipeline._pipeline_details_for_rows(
        state["stage2_all_rows"],
        state,
        [bse_instrument],
    )[0]["Pipeline_details"]
    fundamental_group = next(
        group for group in details["groups"] if group[0] == "Fundamentals"
    )
    assert any(label.endswith("Total Revenue") for _, label in fundamental_group[1])

    table_rows, config = build_scan_table_payload(
        pipeline._pipeline_details_for_rows(
            state["stage2_all_rows"], state, [bse_instrument]
        ),
        {},
    )
    revenue_column = config["rawCols"].index(
        "Fundamentals · financialData · totalRevenue"
    )
    assert table_rows[0]["raw"][revenue_column] == 987654321
    assert config["rawTypes"][revenue_column] == "number"


def test_bse_exchange_selection_excludes_isins_also_listed_on_nse():
    master = pd.DataFrame(
        [
            {"Symbol": "DUAL", "ISIN": "IN_DUAL", "Exchange": "NSE"},
            {"Symbol": "DUAL.BO", "ISIN": "IN_DUAL", "Exchange": "BSE"},
            {"Symbol": "BSEONLY.BO", "ISIN": "IN_BSE", "Exchange": "BSE"},
        ]
    )

    assert pipeline._symbols_for_exchange(master, "BSE") == {"BSEONLY.BO"}
    assert pipeline._symbols_for_exchange(master, "NSE") == {"DUAL"}


def test_pipeline_instrument_selection_has_no_fixed_2500_cap():
    universe = [
        {
            "symbol": f"STOCK{i}",
            "segment": "BSE_EQ",
            "isin": f"IN{i}",
            "instrument_key": f"BSE_EQ|IN{i}",
        }
        for i in range(2501)
    ]

    selected = pipeline._selected_instruments(
        [item["symbol"] for item in universe], universe
    )

    assert len(selected) == 2501


def test_stage2_table_can_include_rejected_individual_picks():
    decision = SimpleNamespace(
        instrument_key="NSE_EQ|ABC",
        symbol="ABC",
        passed=False,
        features={},
        investment_classification={"investment_tag": "REJECT"},
        signal_tier=None,
        score=0,
        reject_reasons=["Jev rule failed"],
    )
    instrument = {
        "instrument_key": "NSE_EQ|ABC",
        "symbol": "ABC",
        "segment": "NSE_EQ",
    }

    rows = pipeline._stage2_table_rows(
        [decision], [instrument], {}, include_rejected=True
    )

    assert len(rows) == 1
    assert rows[0]["Ticker"] == "ABC"
    assert rows[0]["Investment_tag"] == "REJECT"
    assert rows[0]["Passes_filters"] is False


@pytest.mark.parametrize(
    "selection",
    (
        "BSE-listed stocks",
        "All listed stocks (NSE + BSE)",
        "Pick individual stocks",
    ),
)
def test_missing_bse_catalog_does_not_start_market_data_refresh_on_load(selection):
    app = AppTest.from_string(_APP)
    snapshot = {
        "universe": _UNIVERSE,
        "macro": {},
        "updated_at": time.time(),
    }
    with (
        patch.object(pipeline, "read_equity_scanner_meta", return_value=None),
        patch.object(pipeline, "read_equity_scanner_snapshot", return_value=None        ),
        patch.object(pipeline, "read_stage0_cache", return_value=snapshot),
        patch.object(pipeline, "request_stage0_refresh") as request,
        patch("features.equities.scan_table.show_scan_table"),
        patch.object(pipeline, "_advance_automatic_stages"),
    ):
        app.run(timeout=10)
        app.selectbox[0].select(selection).run(timeout=10)

    state = app.session_state["_equity_pipeline_state"]["equities"]
    assert not app.exception
    request.assert_not_called()
    assert state["statuses"][0] == "refresh_required"
    assert "BSE listings" in state["messages"][0]


def test_stage0_does_not_refresh_nonempty_catalog_for_missing_bse_listing():
    initial = {"universe": _UNIVERSE, "macro": {}, "updated_at": time.time()}
    with (
        patch.object(pipeline, "read_stage0_cache", return_value=initial),
        patch.object(pipeline, "read_stage_cache", return_value=None),
        patch.object(
            pipeline,
            "request_stage0_refresh",
        ) as request,
    ):
        with pytest.raises(RuntimeError, match="persisted Stage 0 master"):
            pipeline._stage0_prepare(["ABC.BO"])

    request.assert_not_called()


def test_stage0_reads_matching_turso_universe_without_blocking_on_history():
    fetched_at = time.time() - 3 * 24 * 60 * 60
    cached = {
        "payload": {
            "server_epoch": int(fetched_at),
            "macro": {"^NSEI": {"close": 100, "dma_200": 90}},
            "instruments": _UNIVERSE,
            "missing_symbols": [],
        },
        "fetched_at": fetched_at,
    }
    with (
        patch.object(pipeline, "read_stage0_cache", return_value=None),
        patch.object(pipeline, "read_stage_cache", return_value=cached),
        patch.object(pipeline, "sync_daily_history_sync") as sync,
        patch.object(pipeline, "request_stage0_refresh") as refresh,
    ):
        result = pipeline._stage0_prepare(["ABC"])

    refresh.assert_not_called()
    sync.assert_not_called()
    assert result["instruments"] == _UNIVERSE
    assert result["snapshot"]["macro"]["^NSEI"]["close"] == 100
    assert result["snapshot"]["updated_at"] == fetched_at


@pytest.mark.parametrize("synced_count", (0, 1))
def test_stage2_screens_cached_history_then_refreshes_after_background_sync(
    synced_count,
):
    state = pipeline._new_pipeline_state("signature")
    state["stage0_result"] = {"instruments": _UNIVERSE}
    history_future = Future()
    state["history_future"] = history_future

    def complete_stage1(current_state, _instruments, _session_state):
        current_state["stage1_result"] = {"quotes": {}}
        current_state["statuses"][1] = "success"

    def complete_stage2(current_state, *_args):
        current_state["stage2_attempted"] = True
        current_state["statuses"][2] = "success"

    def start_stage3(current_state, *_args):
        current_state["stage3_attempted"] = True

    with (
        patch.object(pipeline, "_handle_stage1", side_effect=complete_stage1) as stage1,
        patch.object(pipeline, "_handle_stage2", side_effect=complete_stage2) as stage2,
        patch.object(pipeline, "_start_stage3_batch", side_effect=start_stage3) as stage3,
    ):
        assert pipeline._advance_automatic_stages(
            state, ["ABC"], _UNIVERSE
        )

        stage1.assert_called_once()
        stage2.assert_not_called()
        assert state["stage1_result"] is not None

        assert not pipeline._advance_automatic_stages(
            state, ["ABC"], _UNIVERSE
        )
        stage2.assert_called_once()
        assert state["statuses"][2] == "running"
        assert state["messages"][2] == ""
        assert pipeline._stage_display_status(state, 2) == "success"
        stage3.assert_called_once()

        history_future.set_result({"synced": synced_count, "skipped": 0})
        pipeline._advance_automatic_stages(
            state, ["ABC"], _UNIVERSE
        )

    assert stage2.call_count == (2 if synced_count else 1)
    assert stage3.call_count == (2 if synced_count else 1)
    assert state["history_result"] == {"synced": synced_count, "skipped": 0}
    assert state["statuses"][2] == "success"


def test_stage4_starts_automatically_once_stage3_is_ready():
    state = pipeline._new_pipeline_state("signature")
    state["stage1_result"] = {
        "quotes": {"NSE_EQ|ABC": {"last_price": 123.0}},
        "fetched_at": 1234.0,
    }
    state["stage3_attempted"] = True
    state["statuses"][3] = "success"
    candidates = [{"instrument_key": "NSE_EQ|ABC"}]

    with (
        patch.object(
            pipeline, "_stage4_screened_candidates", return_value=candidates
        ),
        patch.object(pipeline, "_start_stage4_batch") as start_stage4,
    ):
        assert pipeline._advance_automatic_stage4(state, _UNIVERSE, {"macro": {}})
        assert not pipeline._advance_automatic_stage4(state, _UNIVERSE, {"macro": {}})
        state["stage1_result"]["fetched_at"] = 1235.0
        assert pipeline._advance_automatic_stage4(state, _UNIVERSE, {"macro": {}})

    assert start_stage4.call_count == 2
    start_stage4.assert_called_with(
        state,
        _UNIVERSE,
        {"macro": {}},
        {"NSE_EQ|ABC": {"last_price": 123.0}},
        1235.0,
    )


def test_stage4_waits_for_stage3_background_work():
    state = pipeline._new_pipeline_state("signature")
    state["stage3_attempted"] = True
    state["stage3_future"] = Future()
    state["statuses"][3] = "running"

    with patch.object(pipeline, "_start_stage4_batch") as start_stage4:
        assert not pipeline._advance_automatic_stage4(state, _UNIVERSE, None)

    start_stage4.assert_not_called()


def test_stage_timestamp_comes_only_from_turso_data():
    state = pipeline._new_pipeline_state("signature")
    pipeline._set_stage(state, 2, "success", "Screen complete.")

    assert state["stage_updated_at"][2] is None
    assert pipeline._stage_updated_label(state, 2) == "No database timestamp"

    with patch.object(pipeline, "turso_is_configured", return_value=True):
        pipeline._record_stage_db_timestamp(state, 2, 1_795_873_800.0)

    assert pipeline._stage_updated_label(state, 2).startswith("DB · ")
    assert pipeline._stage_updated_label(state, 2).endswith("+05:30")
    assert pipeline._stage_updated_label(state, 0) == "No database timestamp"


def test_stage_timestamp_is_not_set_when_turso_is_unavailable():
    state = pipeline._new_pipeline_state("signature")

    with patch.object(pipeline, "turso_is_configured", return_value=False):
        pipeline._record_stage_db_timestamp(state, 2, 1_795_873_800.0)

    assert pipeline._stage_updated_label(state, 2) == "No database timestamp"


def test_stage2_cache_key_changes_when_quotes_change():
    histories = {"NSE_EQ|ABC": pd.DataFrame({"Close": [1.0, 2.0]})}
    base = pipeline._stage2_cache_key(
        _UNIVERSE,
        {"NSE_EQ|ABC": {"last_price": 2.0}},
        histories,
        {},
        pipeline.GatekeeperConfig(),
        {"nifty_price": 100.0, "nifty_dma_200": 90.0},
    )
    same = pipeline._stage2_cache_key(
        _UNIVERSE,
        {"NSE_EQ|ABC": {"last_price": 2.0}},
        histories,
        {},
        pipeline.GatekeeperConfig(),
        {"nifty_price": 100.0, "nifty_dma_200": 90.0},
    )
    changed = pipeline._stage2_cache_key(
        _UNIVERSE,
        {"NSE_EQ|ABC": {"last_price": 3.0}},
        histories,
        {},
        pipeline.GatekeeperConfig(),
        {"nifty_price": 100.0, "nifty_dma_200": 90.0},
    )

    assert base == same
    assert base != changed


def test_scanner_requires_explicit_stock_selection_before_editing_jev_rules():
    app = AppTest.from_string(_APP)
    with (
        patch.object(
            pipeline,
            "read_stage0_cache",
            return_value={"universe": _UNIVERSE, "macro": {}, "updated_at": 1},
        ),
        patch("features.equities.scan_table.show_scan_table"),
        patch.object(pipeline, "_advance_automatic_stages") as advance_stages,
    ):
        app.run(timeout=10)
        app.selectbox[0].select("Pick individual stocks").run(timeout=10)

    assert not app.exception
    assert app.multiselect[0].value == []
    assert app.session_state["market_equities_scan_symbols"] == []
    assert all(label.endswith("0/0`") for label in [
        button.label
        for button in app.button
        if any(stage in button.label for stage in (
            "Universe",
            "Live pulse",
            "Technical screen",
            "Enrichment",
            "AI thesis",
        ))
    ])
    advance_stages.assert_not_called()


def test_opening_jev_controls_does_not_start_a_technical_rescreen():
    from services.stage2_feature_gatekeeper import GatekeeperConfig

    signature = pipeline._key_signature(["ABC"])
    state = pipeline._new_pipeline_state(signature)
    state["statuses"] = ["success", "success", "refresh_required", "success", "idle"]
    state["gatekeeper_config"] = {
        name: getattr(GatekeeperConfig(), name)
        for name in GatekeeperConfig.__dataclass_fields__
    }
    state["gatekeeper_settings_version"] = 4
    app = AppTest.from_string(_APP)
    app.session_state["_equity_pipeline_state"] = {"equities": state}
    with (
        patch.object(
            pipeline,
            "read_stage0_cache",
            return_value={"universe": _UNIVERSE, "macro": {}, "updated_at": 1},
        ),
        patch("features.equities.scan_table.show_scan_table"),
        patch.object(pipeline, "_advance_automatic_stages") as advance_stages,
    ):
        app.run(timeout=10)

    assert not app.exception
    assert state["statuses"] == ["success", "success", "refresh_required", "success", "idle"]
    assert all(control.value for control in app.toggle)
    advance_stages.assert_not_called()


def test_jev_editor_remains_clickable_without_selected_stocks():
    state = pipeline._new_pipeline_state("empty")
    assert pipeline._stage2_editor_disabled(state) is False
    state["statuses"][3] = "running"
    assert pipeline._stage2_editor_disabled(state) is True
    assert "Stage 3" in pipeline._stage2_editor_help(state)
    state["statuses"][3] = "idle"
    state["statuses"][4] = "running"
    assert pipeline._stage2_editor_disabled(state) is True
    assert "Stage 4" in pipeline._stage2_editor_help(state)


def test_changing_one_jev_rule_updates_only_that_rule_and_rescreens():
    app = AppTest.from_string(_APP)
    with (
        patch.object(
            pipeline,
            "read_stage0_cache",
            return_value={"universe": _UNIVERSE, "macro": {}, "updated_at": 1},
        ),
        patch("features.equities.scan_table.show_scan_table"),
        patch.object(pipeline, "_advance_automatic_stages"),
    ):
        app.run(timeout=10)
        app.toggle(key="equities_jev_v5_enabled_min_last_price").set_value(False).run(
            timeout=10
        )

    state = app.session_state["_equity_pipeline_state"]["equities"]
    assert not app.exception
    assert state["gatekeeper_config"]["enable_min_last_price"] is False
    assert all(
        state["gatekeeper_config"][field] is True
        for field in (
            "enable_max_spread_pct",
            "enable_min_daily_volume",
            "enable_min_adx_trend",
            "enable_max_choppiness_index",
            "enable_min_piotroski_score",
            "enable_min_altman_z_score",
            "enable_max_promoter_pledge_pct",
        )
    )
    assert state["statuses"][2] == "idle"


def test_ai_thesis_action_waits_until_screened_stocks_are_available():
    app = AppTest.from_string(_APP)
    with (
        patch.object(
            pipeline,
            "read_stage0_cache",
            return_value={"universe": _UNIVERSE, "macro": {}, "updated_at": 1},
        ),
        patch("features.equities.scan_table.show_scan_table"),
        patch.object(pipeline, "_advance_automatic_stages"),
    ):
        app.run(timeout=10)

    state = app.session_state["_equity_pipeline_state"]["equities"]
    assert not app.exception
    assert app.button(key="equity_pipeline_equities_stage_4").disabled
    assert state["statuses"][4] == "idle"


def test_stage4_generates_theses_for_every_screened_stock_in_one_batch():
    from services.stage2_feature_gatekeeper import GatekeeperDecision

    state = pipeline._new_pipeline_state("batch")
    keys = ["NSE_EQ|ABC", "NSE_EQ|DEF"]
    instruments = [
        {"instrument_key": key, "symbol": key.split("|")[1], "segment": "NSE_EQ"}
        for key in keys
    ]
    state["stage2_decisions"] = {
        key: GatekeeperDecision(
            instrument_key=key,
            symbol=key.split("|")[1],
            passed=True,
            signal_tier="BUY",
            score=0.8,
            features={"last_price": 100, "rsi_14": 55},
        )
        for key in keys
    }
    state["stage2_rows"] = [{"Instrument_key": key} for key in keys]
    state["stage3_results"] = {key: {"status": "ok"} for key in keys}
    quotes = {
        key: {"last_price": 100, "timestamp": time.time()}
        for key in keys
    }
    inline_executor = type(
        "InlineExecutor",
        (),
        {
            "submit": lambda _self, fn, *args: _completed_future(fn, *args),
        },
    )()
    generated = []

    def generate(context, **kwargs):
        generated.append(context)
        return {"thesis": {"symbol": context["symbol"]}}

    with (
        patch.object(pipeline, "get_fundamental_snapshots", return_value={}),
        patch.object(pipeline, "build_governed_ai_payload", side_effect=lambda **kwargs: {
            "symbol": kwargs["symbol"]
        }),
        patch.object(pipeline, "_stage4_gemini_api_key", return_value="test-key"),
        patch.object(pipeline, "generate_governed_ai_thesis_cached", side_effect=generate),
        patch.object(pipeline, "_STAGE4_EXECUTOR", inline_executor),
    ):
        pipeline._start_stage4_batch(
            state,
            instruments,
            {"macro": {}},
            quotes,
            time.time(),
        )
        pipeline._consume_stage4_future(state)

    assert len(generated) == 2
    assert {item["symbol"] for item in generated} == {"ABC", "DEF"}
    assert set(state["stage4_results"]) == set(keys)
    assert state["statuses"][4] == "success"
    assert state["messages"][4] == "AI theses generated for all 2 screened stocks."


def _completed_future(function, *args):
    future = Future()
    future.set_result(function(*args))
    return future


def test_missing_hidden_jev_widget_state_is_restored_from_saved_rules():
    from services.stage2_feature_gatekeeper import GatekeeperConfig

    signature = pipeline._key_signature(["ABC"])
    state = pipeline._new_pipeline_state(signature)
    state["gatekeeper_config"] = {
        name: getattr(GatekeeperConfig(), name)
        for name in GatekeeperConfig.__dataclass_fields__
    }
    state["gatekeeper_config"]["enable_min_last_price"] = False
    state["gatekeeper_settings_version"] = 4
    app = AppTest.from_string(_APP)
    app.session_state["_equity_pipeline_state"] = {"equities": state}
    with (
        patch.object(
            pipeline,
            "read_stage0_cache",
            return_value={"universe": _UNIVERSE, "macro": {}, "updated_at": 1},
        ),
        patch("features.equities.scan_table.show_scan_table"),
        patch.object(pipeline, "_advance_automatic_stages"),
    ):
        app.run(timeout=10)

    assert not app.exception
    assert app.session_state["equities_jev_v5_enabled_min_last_price"] is False
    assert all(
        app.session_state[f"equities_jev_v5_enabled_{name}"] is True
        for name in (
            "max_spread_pct",
            "min_daily_volume",
            "min_adx_trend",
            "max_choppiness_index",
            "min_piotroski_score",
            "min_altman_z_score",
            "max_promoter_pledge_pct",
        )
    )


def test_stale_jev_widget_state_cannot_turn_off_saved_rules():
    from services.stage2_feature_gatekeeper import GatekeeperConfig

    signature = pipeline._key_signature(["ABC"])
    state = pipeline._new_pipeline_state(signature)
    state["gatekeeper_config"] = {
        name: getattr(GatekeeperConfig(), name)
        for name in GatekeeperConfig.__dataclass_fields__
    }
    state["gatekeeper_settings_version"] = 4
    app = AppTest.from_string(_APP)
    app.session_state["_equity_pipeline_state"] = {"equities": state}
    app.session_state["equities_jev_v5_enabled_min_last_price"] = False
    with (
        patch.object(
            pipeline,
            "read_stage0_cache",
            return_value={"universe": _UNIVERSE, "macro": {}, "updated_at": 1},
        ),
        patch("features.equities.scan_table.show_scan_table"),
        patch.object(pipeline, "_advance_automatic_stages"),
    ):
        app.run(timeout=10)

    assert not app.exception
    assert app.session_state["equities_jev_v5_enabled_min_last_price"] is True
    assert all(control.value for control in app.toggle)


def test_stage4_reads_the_gemini_key_saved_in_user_settings():
    with (
        patch.object(pipeline, "configured_value", return_value=""),
        patch.object(
            pipeline.st,
            "session_state",
            {
                "settings_ai_active_config_id": "gemini-config",
                "settings_ai_provider_configs": [
                    {"id": "gemini-config", "provider": "Gemini"},
                ],
                "settings_ai_provider_config_keys": {
                    "gemini-config": " user-settings-key ",
                },
            },
        ),
    ):
        assert pipeline._stage4_gemini_api_key() == "user-settings-key"


def test_stage_totals_follow_each_stages_actual_input_set():
    from services.stage2_feature_gatekeeper import GatekeeperDecision

    state = pipeline._new_pipeline_state("universe")
    state["stage2_decisions"] = {
        f"NSE_EQ|PASS{index}": GatekeeperDecision(
            instrument_key=f"NSE_EQ|PASS{index}",
            symbol=f"PASS{index}",
            passed=True,
            signal_tier="BUY",
            score=80,
            features={"last_price": 123.0},
        )
        for index in range(2)
    }

    totals = pipeline._stage_totals(2763, [{}] * 2500, state)

    assert totals == [2763, 2500, 2500, 2, 2]
    assert pipeline._technical_count_label(state, 3, 3) == "P2 · R1"
    assert pipeline._technical_count_label(state, 0, 0) == "0/0"


def test_completed_live_pulse_stays_green_while_technical_screen_runs():
    state = pipeline._new_pipeline_state("universe")
    state["stage1_result"] = {
        "source": "LIVE",
        "quotes": {"quote-key-1": {}, "quote-key-2": {}},
    }
    state["stage2_attempted"] = True
    state["statuses"][2] = "running"

    counts = pipeline._stage_counts(state, _UNIVERSE)

    assert counts[1] == 2
    assert pipeline._stage_display_status(state, 1) == "success"
    assert pipeline._stage_display_status(state, 2) == "running"


def test_stage3_count_includes_only_enriched_stage2_passes():
    from services.stage2_feature_gatekeeper import GatekeeperDecision

    state = pipeline._new_pipeline_state("universe")
    state["stage2_decisions"] = {
        "NSE_EQ|PASS": GatekeeperDecision(
            instrument_key="NSE_EQ|PASS",
            symbol="PASS",
            passed=True,
            signal_tier="BUY",
            score=80,
            features={"last_price": 123.0},
        ),
        "NSE_EQ|REJECT": GatekeeperDecision(
            instrument_key="NSE_EQ|REJECT",
            symbol="REJECT",
            passed=False,
            signal_tier="REJECTED",
            score=0,
            features={},
        ),
    }
    state["stage3_results"] = {
        "NSE_EQ|PASS": {"news_and_consensus": {"status": "OK"}},
        "NSE_EQ|REJECT": {"news_and_consensus": {"status": "OK"}},
    }

    assert pipeline._stage_counts(
        state,
        [
            {"instrument_key": "NSE_EQ|PASS"},
            {"instrument_key": "NSE_EQ|REJECT"},
        ],
    )[3] == 1


def test_stale_live_pulse_remains_usable_during_technical_screen():
    state = pipeline._new_pipeline_state("universe")
    state["stage1_result"] = {
        "source": "STALE_CACHE",
        "quotes": {"NSE_EQ|ABC": {}},
    }
    state["stage2_attempted"] = True
    state["statuses"][1] = "success"
    state["statuses"][2] = "success"

    assert pipeline._stage_display_status(state, 1) == "success"


def test_stage2_coverage_explains_missing_history_without_blame_on_quotes():
    message = pipeline._stage2_coverage_message(2430, 2500, 2500)

    assert message.startswith("Features: 2430/2500; quotes: 2500/2500.")
    assert "70 stock(s) lack sufficient local daily candle history" in message
    assert "sync history" in message
    assert "refresh quotes" not in message


def test_stage3_coverage_explains_not_fno_as_expected():
    available, message, actionable_gaps = pipeline._stage3_coverage_message(
        {
            "NSE_EQ|ABC": {
                "derivatives": {"status": "NOT_FNO"},
                "news_and_consensus": {"status": "OK"},
            }
        }
    )

    assert available == 1
    assert not actionable_gaps
    assert "1/2 feeds available" in message
    assert "NOT_FNO for 1" in message
    assert "expected for non-F&O stocks" in message


def test_stage3_coverage_marks_provider_throttling_as_actionable():
    available, message, actionable_gaps = pipeline._stage3_coverage_message(
        {
            "NSE_EQ|ABC": {
                "derivatives": {
                    "status": "RATE_LIMITED",
                    "endpoint": "option_contract",
                    "retry_after_seconds": 60,
                },
                "news_and_consensus": {"status": "OK"},
            }
        }
    )

    assert available == 1
    assert actionable_gaps
    assert "RATE_LIMITED" in message
    assert "option_contract endpoint" in message
    assert "retry after 60s" in message


def test_automatic_pipeline_runs_stages_in_order_and_starts_stage3_for_passes():
    state = pipeline._new_pipeline_state("universe")
    state["stage0_result"] = {"instruments": _UNIVERSE}
    call_order = []

    def run_stage1(current, instruments, _session_state):
        call_order.append("stage1")
        current["stage1_result"] = {"quotes": {"NSE_EQ|ABC": {}}}

    def run_stage2(current, _instruments, _config, _market_regime=None):
        call_order.append("stage2")
        current["stage2_attempted"] = True

    def run_stage3(current, _instruments):
        call_order.append("stage3")

    with (
        patch.object(pipeline, "_handle_stage1", side_effect=run_stage1),
        patch.object(pipeline, "_handle_stage2", side_effect=run_stage2),
        patch.object(pipeline, "_start_stage3_batch", side_effect=run_stage3),
    ):
        assert pipeline._advance_automatic_stages(state, ["ABC"], _UNIVERSE)
        assert call_order == ["stage1"]
        assert not pipeline._advance_automatic_stages(state, ["ABC"], _UNIVERSE)

    assert call_order == ["stage1", "stage2", "stage3"]
    assert state["stage1_attempted"] is True
    assert state["stage3_future"] is None


def test_automatic_portfolio_pipeline_includes_rejected_decisions_in_enrichment():
    from services.stage2_feature_gatekeeper import GatekeeperDecision

    state = pipeline._new_pipeline_state("universe")
    state["stage0_result"] = {}
    state["stage1_result"] = {"quotes": {"NSE_EQ|ABC": {}}}
    state["stage1_attempted"] = True
    state["stage2_attempted"] = True
    state["stage2_decisions"] = {
        "NSE_EQ|ABC": GatekeeperDecision(
            instrument_key="NSE_EQ|ABC",
            symbol="ABC",
            passed=False,
            signal_tier="REJECTED",
            score=0,
            features={},
            reject_reasons=["INSUFFICIENT_HISTORY"],
        )
    }

    with patch.object(pipeline, "_start_stage3_batch") as enrich_stock:
        pipeline._advance_automatic_stages(
            state,
            ["ABC"],
            _UNIVERSE,
            enrich_rejected=True,
        )

    enrich_stock.assert_called_once_with(
        state,
        _UNIVERSE,
        include_rejected=True,
    )


def test_automatic_stage3_enriches_all_gatekeeper_approved_stocks():
    from services.stage2_feature_gatekeeper import GatekeeperDecision

    state = pipeline._new_pipeline_state("universe")
    state["stage0_result"] = {}
    state["stage1_result"] = {"quotes": {"NSE_EQ|ABC": {}}}
    state["stage1_attempted"] = True
    state["stage2_attempted"] = True
    state["stage2_decisions"] = {
        "NSE_EQ|ABC": GatekeeperDecision(
            instrument_key="NSE_EQ|ABC",
            symbol="ABC",
            passed=True,
            signal_tier="BUY",
            score=80,
            features={"last_price": 123.0},
        ),
        "NSE_EQ|DEF": GatekeeperDecision(
            instrument_key="NSE_EQ|DEF",
            symbol="DEF",
            passed=True,
            signal_tier="BUY",
            score=75,
            features={"last_price": 90.0},
        ),
    }

    with patch.object(pipeline, "_start_stage3_batch") as enrich_stock:
        pipeline._advance_automatic_stages(state, ["ABC"], _UNIVERSE)

    enrich_stock.assert_called_once_with(state, _UNIVERSE)


def test_stage3_batch_enriches_only_stage2_passes():
    from services.stage2_feature_gatekeeper import GatekeeperDecision

    decisions = [
        GatekeeperDecision(
            instrument_key="NSE_EQ|ABC",
            symbol="ABC",
            passed=True,
            signal_tier="BUY",
            score=80,
            features={"last_price": 123.0},
        ),
        GatekeeperDecision(
            instrument_key="NSE_EQ|DEF",
            symbol="DEF",
            passed=False,
            signal_tier="REJECTED",
            score=0,
            features={"last_price": 90.0},
        ),
    ]
    with patch.object(
        pipeline,
        "get_stage3_enrichment_cached",
        return_value={"news_and_consensus": {"status": "OK"}},
    ) as fetch:
        results, errors = pipeline._stage3_batch_worker(
            decisions,
            _UNIVERSE,
            {},
            "token",
            Queue(),
        )

    assert list(results) == ["NSE_EQ|ABC"]
    assert not errors
    fetch.assert_called_once()


def test_stage3_bulk_cache_hit_skips_per_stock_enrichment_calls():
    from services.stage2_feature_gatekeeper import GatekeeperDecision

    decision = GatekeeperDecision(
        instrument_key="NSE_EQ|ABC",
        symbol="ABC",
        passed=True,
        signal_tier="BUY",
        score=80,
        features={"last_price": 123.0},
    )
    cached = {"NSE_EQ|ABC": {"news_and_consensus": {"status": "OK"}}}
    with (
        patch.object(
            pipeline, "load_cached_stage3_enrichment", return_value=cached
        ) as bulk_read,
        patch.object(pipeline, "get_stage3_enrichment_cached") as fetch,
    ):
        results, errors = pipeline._stage3_batch_worker(
            [decision],
            _UNIVERSE,
            {},
            "token",
            Queue(),
            bulk_cache_lookup=True,
        )

    assert results == cached
    assert not errors
    bulk_read.assert_called_once_with(
        [{"instrument_key": "NSE_EQ|ABC", "symbol": "ABC", "exchange": "NSE"}],
        "token",
    )
    fetch.assert_not_called()


def test_snapshot_hydration_does_not_claim_visible_enrichment_is_running():
    from services.stage2_feature_gatekeeper import GatekeeperDecision

    state = pipeline._new_pipeline_state("universe")
    decision = GatekeeperDecision(
        instrument_key="NSE_EQ|ABC",
        symbol="ABC",
        passed=True,
        signal_tier="BUY",
        score=80,
        features={"last_price": 123.0},
    )
    with (
        patch.object(
            pipeline,
            "_scanner_snapshot_table_rows",
            return_value=(
                [],
                {"NSE_EQ|ABC": decision},
                {},
                {},
                [],
            ),
        ),
        patch.object(pipeline, "_token", return_value="token"),
        patch.object(pipeline, "load_cached_stage3_enrichment", return_value={}),
    ):
        pipeline._hydrate_scanner_snapshot(
            state,
            {"batch_id": "batch-1", "published_at": time.time(), "rows": []},
            _UNIVERSE,
            None,
            [],
        )

    assert state["statuses"][3] == "refresh_required"
    assert state["messages"][3] == (
        "Loaded cached enrichment for 0 of 1 Stage 2-passed stocks; "
        "missing data loads when visible."
    )


def test_snapshot_hydration_bulk_loads_and_maps_persisted_enrichment():
    from services.stage2_feature_gatekeeper import GatekeeperDecision

    state = pipeline._new_pipeline_state("universe")
    decision = GatekeeperDecision(
        instrument_key="NSE_EQ|ABC",
        symbol="ABC",
        passed=True,
        signal_tier="BUY",
        score=80,
        features={"last_price": 123.0},
    )
    rejected = GatekeeperDecision(
        instrument_key="NSE_EQ|REJECT",
        symbol="REJECT",
        passed=False,
        signal_tier="REJECTED",
        score=0,
        features={},
    )
    cached = {
        "NSE_EQ|ABC": {
            "instrument_key": "NSE_EQ|ABC",
            "fetched_at": time.time(),
            "news_and_consensus": {"status": "PERSISTED"},
        }
    }
    with (
        patch.object(
            pipeline,
            "_scanner_snapshot_table_rows",
            return_value=(
                [],
                {"NSE_EQ|ABC": decision, "NSE_EQ|REJECT": rejected},
                {},
                {},
                [],
            ),
        ),
        patch.object(pipeline, "_token", return_value="token"),
        patch.object(
            pipeline, "load_cached_stage3_enrichment", return_value=cached
        ) as bulk_load,
    ):
        pipeline._hydrate_scanner_snapshot(
            state,
            {"batch_id": "batch-1", "published_at": time.time(), "rows": []},
            _UNIVERSE,
            None,
            [],
        )

    assert state["stage3_results"] == cached
    assert state["statuses"][3] == "success"
    bulk_load.assert_called_once_with(
        [{"instrument_key": "NSE_EQ|ABC", "symbol": "ABC", "exchange": "NSE"}],
        "token",
    )


def test_portfolio_stage3_enriches_rejected_stocks_when_requested():
    from services.stage2_feature_gatekeeper import GatekeeperDecision

    rejected = GatekeeperDecision(
        instrument_key="NSE_EQ|ABC",
        symbol="ABC",
        passed=False,
        signal_tier="REJECTED",
        score=0,
        features={},
    )
    with patch.object(
        pipeline,
        "get_stage3_enrichment_cached",
        return_value={"news_and_consensus": {"status": "OK"}},
    ) as fetch:
        results, errors = pipeline._stage3_batch_worker(
            [rejected],
            _UNIVERSE,
            {},
            "token",
            Queue(),
            include_rejected=True,
        )

    assert list(results) == ["NSE_EQ|ABC"]
    assert not errors
    fetch.assert_called_once()


def test_stage3_batch_fetches_multiple_stocks_concurrently_with_a_bound():
    from services.stage2_feature_gatekeeper import GatekeeperDecision

    decisions = [
        GatekeeperDecision(
            instrument_key=f"NSE_EQ|SYM{index}",
            symbol=f"SYM{index}",
            passed=True,
            signal_tier="BUY",
            score=80,
            features={"last_price": 123.0},
        )
        for index in range(8)
    ]
    instruments = [
        {
            "instrument_key": decision.instrument_key,
            "symbol": decision.symbol,
            "segment": "NSE_EQ",
        }
        for decision in decisions
    ]
    active = 0
    max_active = 0
    lock = Lock()

    def fetch(**kwargs):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.03)
        with lock:
            active -= 1
        return {"news_and_consensus": {"status": "OK"}}

    with patch.object(pipeline, "get_stage3_enrichment_cached", side_effect=fetch):
        results, errors = pipeline._stage3_batch_worker(
            decisions, instruments, {}, "token", Queue()
        )

    assert len(results) == 8
    assert not errors
    assert 1 < max_active <= pipeline._STAGE3_MAX_CONCURRENCY


def test_stage3_progress_is_visible_while_batch_is_running():
    state = pipeline._new_pipeline_state("universe")
    state["stage3_future"] = Future()
    state["stage3_progress_events"] = Queue()
    state["stage3_progress_events"].put(
        {
            "completed": 2,
            "enriched_delta": 2,
            "total": 5,
            "current": "XYZ",
        }
    )

    pipeline._consume_stage3_future(state)

    assert state["statuses"][3] == "running"
    assert state["stage3_progress"]["enriched"] == 2
    assert "2 of 5 stocks" in state["messages"][3]
    assert "XYZ" in state["messages"][3]


def test_stage3_results_are_visible_before_background_batch_finishes():
    state = pipeline._new_pipeline_state("universe")
    state["stage3_future"] = Future()
    state["stage3_progress_events"] = Queue()
    state["stage3_progress_events"].put(
        {
            "completed": 1,
            "enriched_delta": 1,
            "total": 3,
            "current": "ABC",
            "result_key": "NSE_EQ|ABC",
            "result": {"news_and_consensus": {"status": "OK"}},
        }
    )

    pipeline._consume_stage3_future(state)

    assert state["stage3_results"] == {
        "NSE_EQ|ABC": {"news_and_consensus": {"status": "OK"}}
    }


def test_background_stage1_refresh_restarts_cached_screen_and_enrichment():
    state = pipeline._new_pipeline_state("universe")
    state["stage1_future"] = Future()
    state["stage2_attempted"] = True
    state["stage3_attempted"] = True
    state["stage1_future"].set_result(
        {"source": "LIVE_API", "quotes": {"NSE_EQ|ABC": {"last_price": 123.0}}}
    )

    pipeline._consume_stage1_future(state)

    assert state["stage1_result"]["quotes"]["NSE_EQ|ABC"]["last_price"] == 123.0
    assert state["statuses"][1] == "success"
    assert not state["stage2_attempted"]
    assert not state["stage3_attempted"]
    assert "Live quotes refreshed" in state["messages"][2]


def test_selected_bse_ticker_resolves_only_to_bse_equity_listing():
    universe = [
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
    ]

    selected = pipeline._selected_instruments(["ABC.BO"], universe)

    assert [row["instrument_key"] for row in selected] == ["BSE_EQ|ABC"]


def test_unqualified_symbol_uses_bse_when_no_nse_listing_is_available():
    selected = pipeline._selected_instruments(
        ["ABC"],
        [
            {
                "symbol": "ABC",
                "segment": "BSE_EQ",
                "instrument_type": "EQ",
                "instrument_key": "BSE_EQ|ABC",
                "isin": "INABC",
            }
        ],
    )

    assert [row["instrument_key"] for row in selected] == ["BSE_EQ|ABC"]


def test_stage2_rows_convert_gatekeeper_decisions_to_table_contract():
    from services.stage2_feature_gatekeeper import GatekeeperDecision

    decision = GatekeeperDecision(
        instrument_key="NSE_EQ|ABC",
        symbol="ABC",
        passed=True,
        signal_tier="BUY",
        score=72.0,
        features={
            "last_price": 120.0,
            "sma_20": 115.0,
            "rsi_14": 56.0,
            "above_vwap": True,
            "adx_14": 25.0,
            "choppiness_14": 50.0,
        },
    )

    rows = pipeline._stage2_table_rows(
        [
            decision,
            GatekeeperDecision(
                instrument_key="NSE_EQ|DEF",
                symbol="DEF",
                passed=False,
                signal_tier="REJECTED",
                score=0.0,
                features={"last_price": 90.0},
            ),
        ],
        _UNIVERSE,
        {"NSE_EQ|ABC": {"last_price": 120.0, "close": 118.0}},
    )

    assert rows[0]["Ticker"] == "ABC"
    assert rows[0]["Recommendation"] == "BUY"
    assert rows[0]["Investment_tag"] == "REJECT"
    assert rows[0]["Passes_filters"] is True
    assert rows[0]["Price"] == 120.0
    assert rows[0]["Total_signals"] == 22
    assert len(rows[0]["Indicator_checks"]) == 22
    assert rows[0]["Indicator_checks"][0][0] == "SMA 20"


def test_technical_indicator_table_lists_all_22_calculated_features():
    rows = pipeline._technical_indicator_table(
        {
            "last_price": 120,
            "sma_20": 115,
            "sma_50": 110,
            "sma_200": 100,
            "ema_21": 117,
            "macd_line": 1.2,
            "macd_signal": 0.8,
            "macd_hist": 0.4,
            "rsi_14": 56,
            "bb_upper": 125,
            "bb_lower": 105,
            "bb_width_pct": 12,
            "atr_14": 3,
            "atr_percentile": 40,
            "squeeze_alert": False,
            "adx_14": 25,
            "choppiness_14": 50,
            "mfi_14": 60,
            "vpt": 1,
            "rvol_20": 1.2,
            "stoch_k": 55,
            "roc_10": 3,
            "dist_52w_high_pct": -5,
        }
    )

    assert len(rows) == 22
    assert all(row["Value"] != "Unavailable" for row in rows)
    assert next(row for row in rows if row["Indicator"] == "ADX 14")["Read"] == "Positive"


def test_pipeline_stock_details_are_grouped_for_the_expanded_table_row():
    from services.stage2_feature_gatekeeper import GatekeeperDecision

    state = pipeline._new_pipeline_state("universe")
    decision = GatekeeperDecision(
        instrument_key="NSE_EQ|ABC",
        symbol="ABC",
        passed=True,
        signal_tier="BUY",
        score=72,
        features={"last_price": 120, "sma_20": 115, "adx_14": 25},
    )
    state["stage2_decisions"] = {"NSE_EQ|ABC": decision}
    state["stage1_result"] = {
        "quotes": {"NSE_EQ|ABC": {"last_price": 120, "vwap": 119}}
    }
    state["stage2_fundamentals"] = {"ABC": {"sector": "Technology"}}
    state["stage3_results"] = {
        "NSE_EQ|ABC": {
            "derivatives": {"status": "NOT_FNO"},
            "news_and_consensus": {"status": "OK", "sector": "Technology"},
        }
    }
    state["stage4_results"] = {
        "NSE_EQ|ABC": {
            "thesis": {
                "confidence_score": 0.87,
                "stance": "BUY",
                "executive_thesis": "Relative strength supports the thesis.",
            }
        }
    }
    rows = pipeline._stage2_table_rows(
        [decision],
        _UNIVERSE,
        {"NSE_EQ|ABC": {"last_price": 120, "vwap": 119}},
    )

    detailed_rows = pipeline._pipeline_details_for_rows(
        rows,
        state,
        _UNIVERSE,
        {"nifty": 22000},
    )

    details = detailed_rows[0]["Pipeline_details"]
    assert detailed_rows[0]["AI_confidence"] == 87.0
    group_names = [group[0] for group in details["groups"]]
    assert group_names == [
        "Company and listing",
        "Live quote",
        "Technical indicators",
        "Jev screening",
        "Investment classification",
        "Fundamentals",
        "Derivatives and options",
        "Analyst outlook",
        "Recent news",
        "Market context",
        "AI thesis",
    ]
    assert len(
        next(group for group in details["groups"] if group[0] == "Technical indicators")[1]
    ) == 22
    assert details["group_ratings"]["Technical indicators"] == {
        "positive": 2,
        "rated": 2,
    }


def test_pipeline_stock_panels_explain_missing_feeds():
    from services.stage2_feature_gatekeeper import GatekeeperDecision

    decision = GatekeeperDecision(
        instrument_key="NSE_EQ|ABC",
        symbol="ABC",
        passed=True,
        signal_tier="BUY",
        score=72,
        features={"last_price": 120},
    )
    rows = pipeline._stage2_table_rows([decision], _UNIVERSE, {})

    detailed_rows = pipeline._pipeline_details_for_rows(
        rows,
        pipeline._new_pipeline_state("universe"),
        _UNIVERSE,
    )

    details = detailed_rows[0]["Pipeline_details"]
    values = details["indicators"]
    groups = {
        title: {label: values[key][0] for key, label in items}
        for title, items in details["groups"]
    }
    assert groups["Live quote"]["Status"] == "Quote not available"
    assert groups["Market context"]["Status"] == "Macro context not available"
    assert groups["AI thesis"]["Status"] == "Run AI thesis to generate a governed view"


def test_stage4_context_uses_all_final_passes_not_rejected_stocks():
    from services.stage2_feature_gatekeeper import GatekeeperDecision

    state = pipeline._new_pipeline_state("universe")
    state["stage2_decisions"] = {
        "NSE_EQ|ABC": GatekeeperDecision(
            instrument_key="NSE_EQ|ABC",
            symbol="ABC",
            passed=True,
            signal_tier="BUY",
            score=82,
            features={"last_price": 120, "rsi_14": 56},
        ),
        "NSE_EQ|DEF": GatekeeperDecision(
            instrument_key="NSE_EQ|DEF",
            symbol="DEF",
            passed=False,
            signal_tier="REJECTED",
            score=0,
            features={"last_price": 90},
        ),
        "NSE_EQ|GHI": GatekeeperDecision(
            instrument_key="NSE_EQ|GHI",
            symbol="GHI",
            passed=True,
            signal_tier="STRONG_BUY",
            score=91,
            features={"last_price": 210, "adx_14": 28, "rvol_20": 1.4},
        ),
        "NSE_EQ|OLD": GatekeeperDecision(
            instrument_key="NSE_EQ|OLD",
            symbol="OLD",
            passed=True,
            signal_tier="BUY",
            score=90,
            features={"last_price": 150},
        ),
    }
    state["stage2_rows"] = [
        {"Instrument_key": "NSE_EQ|ABC"},
        {"Instrument_key": "NSE_EQ|DEF"},
        {"Instrument_key": "NSE_EQ|GHI"},
    ]

    candidates = pipeline._stage4_screened_candidates(
        state,
        [
            {"instrument_key": "NSE_EQ|ABC", "symbol": "ABC", "segment": "NSE_EQ"},
            {"instrument_key": "NSE_EQ|DEF", "symbol": "DEF", "segment": "NSE_EQ"},
            {"instrument_key": "NSE_EQ|GHI", "symbol": "GHI", "segment": "NSE_EQ"},
        ],
        {"NSE_EQ|ABC": {"last_price": 121}},
    )

    assert [candidate["symbol"] for candidate in candidates] == ["ABC", "GHI"]
    assert candidates[0]["last_price"] == 121
    assert candidates[0]["gatekeeper_score"] == 82
