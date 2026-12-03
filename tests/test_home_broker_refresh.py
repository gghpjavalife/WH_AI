import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from streamlit.testing.v1 import AppTest

from application import dashboard


class HomeBrokerRefreshTests(unittest.TestCase):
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
        self.assertTrue(app.toggle[0].value)
        self.assertIn("workspace_refresh_home", {item.key for item in app.button})

    def test_broker_api_sync_requires_manual_request_or_enabled_auto_refresh(self):
        state = {
            "token": "session-token",
            "broker_state": object(),
            "home_broker_refresh_requested": False,
            "home_broker_auto_refresh": False,
            "home_broker_auto_refresh_due": False,
            "broker_sync_in_progress": False,
        }
        with patch.object(dashboard.st, "session_state", state):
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
        with patch.object(dashboard.st, "session_state", state):
            self.assertTrue(dashboard._mark_home_auto_refresh_due())
            self.assertTrue(state["home_broker_auto_refresh_due"])
            self.assertFalse(dashboard._mark_home_auto_refresh_due())
            self.assertTrue(dashboard._should_sync_broker_data())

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

    def test_account_switch_enables_auto_refresh_by_default(self):
        app = AppTest.from_string("""
import streamlit as st
from application import dashboard
dashboard._complete_broker_login("Zerodha", object(), "new-token")
st.write(st.session_state.get("home_broker_auto_refresh"))
""")
        app.session_state["home_broker_auto_refresh"] = True
        app.session_state["home_broker_auto_refresh_due"] = True
        with patch.object(dashboard, "_cancel_holding_jobs"), \
                patch.object(dashboard, "cancel_scanner_jobs"):
            app.run(timeout=10)
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state["broker_name"], "Zerodha")
        self.assertTrue(app.session_state["home_broker_auto_refresh"])
        self.assertTrue(app.session_state["home_broker_auto_refresh_due"])


if __name__ == "__main__":
    unittest.main()
