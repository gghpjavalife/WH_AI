import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from streamlit.testing.v1 import AppTest

from streamlit.testing.v1 import AppTest

from application import dashboard
from features.home import workspace as home_workspace


class HomeBrokerRefreshTests(unittest.TestCase):
    def test_successful_fragment_refresh_reruns_home_with_updated_broker_data(self):
        app = AppTest.from_string("""
import pandas as pd
import streamlit as st
from application import dashboard

class Broker:
    def fetch_balance(self, token):
        return 1234.5
    def fetch_positions(self, token):
        return pd.DataFrame(columns=dashboard.PORTFOLIO_COLUMNS)
    def fetch_holdings(self, token):
        return pd.DataFrame(columns=dashboard.PORTFOLIO_COLUMNS)
    def fetch_mutual_fund_holdings(self, token):
        return pd.DataFrame(columns=["Fund", "Units", "Avg_NAV", "Latest_NAV"])

st.session_state.setdefault("token", "session-token")
st.session_state.setdefault("broker_state", Broker())
st.session_state.setdefault("broker_name", "Upstox")
st.session_state.setdefault("home_broker_refresh_requested", True)
st.session_state.setdefault("home_broker_auto_refresh", False)
st.session_state.setdefault("home_broker_auto_refresh_due", False)
st.session_state.setdefault("broker_sync_in_progress", False)
st.session_state.setdefault("broker_refresh_backoff_until", None)
st.session_state.setdefault("balance", 0.0)
st.session_state.setdefault("portfolio", pd.DataFrame(columns=dashboard.PORTFOLIO_COLUMNS))
st.session_state.setdefault("equity_holdings", pd.DataFrame(columns=dashboard.PORTFOLIO_COLUMNS))
st.session_state.setdefault("mutual_funds", pd.DataFrame(columns=["Fund", "Units", "Avg_NAV", "Latest_NAV"]))
st.session_state.setdefault("risk_alerts", [])
st.session_state.setdefault("risk_errors", [])
st.session_state.setdefault("risk_high_water", {})
st.session_state.setdefault("alerted_risk_channels", [])
dashboard._is_nightly_settlement_window = lambda *args, **kwargs: False
dashboard._active_broker_refresh_backoff = lambda *args, **kwargs: None
dashboard.sync_home_holdings_scanner_cache = lambda *args, **kwargs: None
dashboard._polling_sequence()
st.write(st.session_state["balance"])
""")
        app.run(timeout=20)

        self.assertFalse(app.exception)
        self.assertEqual(app.session_state["balance"], 1234.5)
        self.assertIsNotNone(app.session_state["last_sync"])

    def test_home_fragment_polling_requires_connected_broker_and_market_hours(self):
        state = {"token": None, "broker_state": None}
        with (
            patch.object(home_workspace.st, "session_state", state),
            patch.object(
                home_workspace.st,
                "fragment",
                side_effect=lambda **_kwargs: lambda function: function,
            ) as fragment,
        ):
            self.assertIsNone(
                home_workspace._home_fragment_interval(
                    datetime(2026, 12, 4, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
                )
            )
            home_workspace._render_home_fragment(lambda: None, "30s")
        fragment.assert_called_once_with(run_every=None)

        state.update(token="token", broker_state=object())
        with patch.object(home_workspace.st, "session_state", state):
            self.assertEqual(
                home_workspace._home_fragment_interval(
                    datetime(2026, 12, 4, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
                ),
                "30s",
            )
            for timestamp in (
                datetime(2026, 12, 5, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata")),
                datetime(2026, 12, 4, 9, 14, tzinfo=ZoneInfo("Asia/Kolkata")),
                datetime(2026, 12, 4, 15, 31, tzinfo=ZoneInfo("Asia/Kolkata")),
            ):
                self.assertIsNone(home_workspace._home_fragment_interval(timestamp))

    def test_indexeddb_user_settings_hydration_runs_once_per_session(self):
        state = {"idb_hydrated": False}
        with (
            patch.object(dashboard.st, "session_state", state),
            patch.object(dashboard, "_tenant_identifier", return_value="user-1"),
            patch.object(dashboard, "get_storage_provider") as provider,
            patch.object(dashboard, "load_user_settings", return_value={"theme": "dark"}) as load,
            patch.object(dashboard, "apply_settings_to_session") as apply,
        ):
            provider.return_value.get_or_create_device_id.return_value = "device-1"
            dashboard._load_user_settings_for_user()
            dashboard._load_user_settings_for_user()

        load.assert_called_once_with("user-1")
        apply.assert_called_once_with({"theme": "dark"})
        self.assertTrue(state["idb_hydrated"])

    def test_home_refresh_control_renders_without_connected_account(self):
        app = AppTest.from_string("""
import streamlit as st
from application.dashboard import _render_workspace_account_context
st.session_state["last_sync"] = None
st.session_state["sync_failed"] = False
st.session_state["broker_data_errors"] = {}
st.session_state["broker_name"] = "Upstox"
st.session_state["token"] = "session-token"
st.session_state["broker_state"] = object()
_render_workspace_account_context("home", "")
""")
        app.run(timeout=10)
        self.assertFalse(app.exception)
        self.assertIn("home_broker_auto_refresh", {item.key for item in app.toggle})
        self.assertEqual(
            app.toggle(key="home_broker_auto_refresh").label,
            "Auto",
        )
        self.assertIn("workspace_refresh_home", {item.key for item in app.button})
        self.assertEqual(
            next(
                item.label
                for item in app.button
                if item.key == "workspace_refresh_home"
            ),
            "Refresh",
        )
        self.assertEqual(
            app.button[-1].key,
            "workspace_disconnect_home",
        )
        self.assertFalse(
            any("Broker synced:" in item.value for item in app.caption)
        )

    def test_account_context_is_not_rendered_for_other_workspaces(self):
        app = AppTest.from_string("""
import streamlit as st
from application.dashboard import _render_workspace_account_context
st.session_state["last_sync"] = None
st.session_state["sync_failed"] = False
st.session_state["broker_data_errors"] = {}
st.session_state["broker_name"] = "Upstox"
_render_workspace_account_context("equities", "Test User")
""")
        app.run(timeout=10)

        self.assertFalse(app.exception)
        self.assertFalse(app.button)
        self.assertFalse(app.toggle)
        self.assertFalse(app.caption)

    def test_broker_api_sync_requires_manual_request_or_enabled_auto_refresh(self):
        state = {
            "token": "session-token",
            "broker_state": object(),
            "home_broker_refresh_requested": False,
            "home_broker_auto_refresh": False,
            "home_broker_auto_refresh_due": False,
            "broker_sync_in_progress": False,
        }
        with (
            patch.object(dashboard.st, "session_state", state),
            patch.object(dashboard, "_is_nightly_settlement_window", return_value=False),
        ):
            self.assertFalse(dashboard._should_sync_broker_data())
            state["home_broker_auto_refresh_due"] = True
            self.assertFalse(dashboard._should_sync_broker_data())
            state["home_broker_auto_refresh"] = True
            self.assertTrue(dashboard._should_sync_broker_data())
            state["broker_sync_in_progress"] = True
            self.assertFalse(dashboard._should_sync_broker_data())
            state["broker_sync_in_progress"] = False
            state["home_broker_auto_refresh"] = False
            state["home_broker_auto_refresh_due"] = False
            state["home_broker_refresh_requested"] = True
            self.assertTrue(dashboard._should_sync_broker_data())

    def test_auto_refresh_scheduler_requests_app_poll_on_first_sync(self):
        state = {
            "token": "session-token",
            "broker_state": object(),
            "home_broker_auto_refresh": True,
            "home_broker_auto_refresh_due": False,
            "broker_sync_in_progress": False,
            "last_sync_attempt": None,
        }
        with (
            patch.object(dashboard.st, "session_state", state),
            patch.object(dashboard, "_is_nightly_settlement_window", return_value=False),
        ):
            self.assertTrue(dashboard._mark_home_auto_refresh_due())
            self.assertTrue(state["home_broker_auto_refresh_due"])
            self.assertFalse(dashboard._mark_home_auto_refresh_due())
            self.assertTrue(dashboard._should_sync_broker_data())

    def test_auto_refresh_skips_nightly_settlement_but_manual_refresh_is_allowed(self):
        state = {
            "token": "session-token",
            "broker_state": object(),
            "home_broker_auto_refresh": True,
            "home_broker_auto_refresh_due": True,
            "broker_sync_in_progress": False,
            "last_sync_attempt": None,
            "home_broker_refresh_requested": False,
        }
        late_evening = datetime(2026, 12, 4, 23, 56, tzinfo=ZoneInfo("Asia/Kolkata"))
        with patch.object(dashboard.st, "session_state", state):
            self.assertFalse(dashboard._mark_home_auto_refresh_due(late_evening))
            self.assertFalse(state["home_broker_auto_refresh_due"])
            self.assertFalse(dashboard._should_sync_broker_data())
            self.assertEqual(
                dashboard._home_auto_refresh_pause_message(late_evening),
                "Broker auto-refresh paused during nightly settlement "
                "(23:55–01:30 IST)",
            )
            dashboard._request_broker_refresh()
            self.assertTrue(dashboard._should_sync_broker_data())

    def test_http_423_sets_ten_minute_auto_refresh_cooldown(self):
        now = datetime(2026, 12, 4, 14, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
        state = {
            "token": "session-token",
            "broker_state": object(),
            "home_broker_auto_refresh": True,
            "home_broker_auto_refresh_due": True,
            "broker_sync_in_progress": False,
            "last_sync_attempt": None,
            "home_broker_refresh_requested": False,
        }
        with patch.object(dashboard.st, "session_state", state):
            self.assertTrue(
                dashboard._record_broker_refresh_backoff(
                    dashboard.BrokerAPIError(
                        "Upstox temporarily locked request (HTTP 423)."
                    ),
                    now=now,
                )
            )
            self.assertEqual(
                state["broker_refresh_backoff_until"],
                now + timedelta(minutes=10),
            )
            self.assertFalse(dashboard._mark_home_auto_refresh_due(now))
            self.assertFalse(dashboard._should_sync_broker_data())
            self.assertEqual(
                dashboard._home_auto_refresh_pause_message(now),
                "Broker ledger locked (HTTP 423) — auto-refresh paused for 10m",
            )
            self.assertTrue(dashboard._mark_home_auto_refresh_due(
                now + timedelta(minutes=10, seconds=1)
            ))
            self.assertIsNone(state["broker_refresh_backoff_until"])

    def test_http_423_during_settlement_pauses_until_0130_ist(self):
        now = datetime(2026, 12, 5, 0, 48, tzinfo=ZoneInfo("Asia/Kolkata"))
        state = {
            "token": "session-token",
            "broker_state": object(),
            "home_broker_auto_refresh": True,
            "home_broker_auto_refresh_due": False,
            "broker_sync_in_progress": False,
            "last_sync_attempt": None,
            "home_broker_refresh_requested": False,
        }
        with patch.object(dashboard.st, "session_state", state):
            self.assertTrue(
                dashboard._record_broker_refresh_backoff(
                    dashboard.BrokerAPIError("Cash refresh failed (HTTP 423)."),
                    now=now,
                )
            )
            resume_at = datetime(
                2026, 12, 5, 1, 30, tzinfo=ZoneInfo("Asia/Kolkata")
            )
            self.assertEqual(state["broker_refresh_backoff_until"], resume_at)
            self.assertEqual(
                dashboard._home_auto_refresh_pause_message(now),
                "Broker ledger locked (HTTP 423) — auto-refresh paused until "
                "01:30 IST",
            )
            self.assertFalse(dashboard._mark_home_auto_refresh_due(
                datetime(2026, 12, 5, 1, 29, tzinfo=ZoneInfo("Asia/Kolkata"))
            ))
            self.assertTrue(dashboard._mark_home_auto_refresh_due(
                datetime(2026, 12, 5, 1, 31, tzinfo=ZoneInfo("Asia/Kolkata"))
            ))
            self.assertIsNone(state["broker_refresh_backoff_until"])

    def test_http_423_just_before_midnight_pauses_until_next_day_0130(self):
        now = datetime(2026, 12, 4, 23, 56, tzinfo=ZoneInfo("Asia/Kolkata"))
        state = {"broker_refresh_backoff_until": None}
        with patch.object(dashboard.st, "session_state", state):
            self.assertTrue(
                dashboard._record_broker_refresh_backoff(
                    dashboard.BrokerAPIError("Cash refresh failed (HTTP 423)."),
                    now=now,
                )
            )
        self.assertEqual(
            state["broker_refresh_backoff_until"],
            datetime(2026, 12, 5, 1, 30, tzinfo=ZoneInfo("Asia/Kolkata")),
        )

    def test_manual_refresh_clears_423_cooldown(self):
        state = {
            "broker_refresh_backoff_until": datetime.now(ZoneInfo("Asia/Kolkata"))
            + timedelta(minutes=10),
            "home_broker_refresh_requested": False,
        }
        with patch.object(dashboard.st, "session_state", state):
            dashboard._request_broker_refresh()

        self.assertIsNone(state["broker_refresh_backoff_until"])
        self.assertTrue(state["home_broker_refresh_requested"])

    def test_auto_refresh_control_is_not_in_user_settings(self):
        source = """
import streamlit as st
from ui.user_settings import _settings_dialog
_settings_dialog("auto-refresh-test-user")
"""
        app = AppTest.from_string(source).run(timeout=10)

        self.assertFalse(app.exception)
        self.assertNotIn(
            "settings_home_broker_auto_refresh",
            {widget.key for widget in app.toggle},
        )

    def test_auto_refresh_control_state_is_isolated_and_disconnect_resets_it(self):
        source = """
import streamlit as st
from application import dashboard
if st.session_state.get("trigger_disconnect"):
    dashboard._logout()
else:
    dashboard._on_home_broker_auto_refresh_changed()
st.write({
    "auto": st.session_state.get("home_broker_auto_refresh"),
    "due": st.session_state.get("home_broker_auto_refresh_due"),
    "requested": st.session_state.get("home_broker_refresh_requested"),
    "token": st.session_state.get("token"),
})
"""
        first = AppTest.from_string(source)
        first.session_state["home_broker_auto_refresh"] = True
        first.session_state["token"] = "session-one-token"
        first.session_state["broker_refresh_backoff_until"] = datetime.now(
            ZoneInfo("Asia/Kolkata")
        ) + timedelta(minutes=10)
        with patch.object(dashboard, "_cancel_holding_jobs"), \
                patch.object(dashboard, "cancel_scanner_jobs"):
            first.run(timeout=10)
        self.assertFalse(first.exception)
        self.assertTrue(first.session_state["home_broker_auto_refresh_due"])
        self.assertEqual(first.session_state["token"], "session-one-token")

        second = AppTest.from_string(source)
        second.session_state["home_broker_auto_refresh"] = False
        second.session_state["token"] = "session-two-token"
        second.run(timeout=10)
        self.assertFalse(second.exception)
        self.assertFalse(second.session_state.get("home_broker_auto_refresh_due", False))
        self.assertEqual(second.session_state["token"], "session-two-token")
        self.assertTrue(first.session_state["home_broker_auto_refresh_due"])

        first.session_state["trigger_disconnect"] = True
        with patch.object(dashboard, "_cancel_holding_jobs"), \
                patch.object(dashboard, "cancel_scanner_jobs"):
            first.run(timeout=10)
        self.assertFalse(first.exception)
        self.assertFalse(first.session_state["home_broker_auto_refresh"])
        self.assertFalse(first.session_state["home_broker_auto_refresh_due"])
        self.assertIsNone(first.session_state["token"])
        self.assertIsNone(first.session_state["broker_refresh_backoff_until"])

    def test_account_switch_enables_auto_refresh_by_default(self):
        app = AppTest.from_string("""
import streamlit as st
from application import dashboard
dashboard._complete_broker_login("Zerodha", object(), "new-token")
st.write(st.session_state.get("home_broker_auto_refresh"))
""")
        app.session_state["home_broker_auto_refresh"] = True
        app.session_state["home_broker_auto_refresh_due"] = True
        app.session_state["broker_refresh_backoff_until"] = datetime.now(
            ZoneInfo("Asia/Kolkata")
        ) + timedelta(minutes=10)
        with patch.object(dashboard, "_cancel_holding_jobs"), \
                patch.object(dashboard, "cancel_scanner_jobs"):
            app.run(timeout=10)
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state["broker_name"], "Zerodha")
        self.assertTrue(app.session_state["home_broker_auto_refresh"])
        self.assertFalse(app.session_state["home_broker_auto_refresh_due"])
        self.assertTrue(app.session_state["broker_initial_sync_pending"])
        self.assertIsNone(app.session_state["broker_refresh_backoff_until"])

    def test_initial_broker_sync_runs_even_when_auto_refresh_is_off(self):
        state = {
            "token": "token",
            "broker_state": object(),
            "home_broker_auto_refresh": False,
            "home_broker_auto_refresh_due": False,
            "broker_initial_sync_pending": True,
            "home_broker_refresh_requested": False,
            "broker_sync_in_progress": False,
        }
        with (
            patch.object(dashboard.st, "session_state", state),
            patch.object(dashboard, "_is_nightly_settlement_window", return_value=False),
        ):
            self.assertTrue(dashboard._should_sync_broker_data())

    def test_initial_broker_sync_waits_out_nightly_settlement(self):
        state = {
            "token": "token",
            "broker_state": object(),
            "home_broker_auto_refresh": False,
            "home_broker_auto_refresh_due": False,
            "broker_initial_sync_pending": True,
            "home_broker_refresh_requested": False,
            "broker_sync_in_progress": False,
        }
        with (
            patch.object(dashboard.st, "session_state", state),
            patch.object(dashboard, "_is_nightly_settlement_window", return_value=True),
        ):
            self.assertFalse(dashboard._should_sync_broker_data())


if __name__ == "__main__":
    unittest.main()
