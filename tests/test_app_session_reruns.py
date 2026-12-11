import threading
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from runpy import run_path
from unittest.mock import patch

from application import dashboard
from streamlit.testing.v1 import AppTest


class AppSessionRerunTests(unittest.TestCase):
    def test_concurrent_sessions_each_render_on_every_run(self):
        barrier = threading.Barrier(2, timeout=5)

        def render_session():
            barrier.wait()

        path = str(Path(__file__).resolve().parents[1] / "app.py")
        with patch.object(dashboard, "main", side_effect=render_session) as main:
            for _ in range(2):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    list(pool.map(run_path, [path, path]))
            self.assertEqual(main.call_count, 4)

    def test_broker_change_discards_pending_scanner_jobs(self):
        for action in ('_complete_broker_login("Upstox", "adapter", "token")', '_logout()'):
            with self.subTest(action=action):
                app = AppTest.from_string(
                    "from application.dashboard import "
                    "_initialize_session, _complete_broker_login, _logout\n"
                    "_initialize_session()\n" + action + "\n"
                )
                future = Future()
                cancel = threading.Event()
                app.session_state["_market_scan_jobs"] = {
                    "equities": {"future": future, "cancel": cancel}
                }
                app.run(timeout=10)
                self.assertFalse(app.exception)
                self.assertTrue(cancel.is_set())
                self.assertTrue(future.cancelled())
                self.assertNotIn("_market_scan_jobs", app.session_state)

    def test_disconnected_home_renders_no_other_workspace_or_timer(self):
        app = AppTest.from_string(
            "from application import dashboard\n"
            "dashboard._initialize_session()\n"
            "dashboard._show_login()\n"
        )
        with (
            patch.object(dashboard, "_render_broker_connection"),
            patch.object(dashboard, "_render_asset_workspace") as render_asset,
            patch.object(dashboard, "render_market_scanner") as render_scanner,
            patch.object(dashboard, "render_cart_workspace") as render_cart,
            patch.object(dashboard, "render_footer"),
            patch.object(dashboard.st, "fragment") as fragment,
        ):
            app.run(timeout=10)

        self.assertFalse(app.exception)
        self.assertEqual(app.segmented_control[0].value, "Portfolio")
        render_asset.assert_not_called()
        render_scanner.assert_not_called()
        render_cart.assert_not_called()
        fragment.assert_not_called()

    def test_explore_tabs_route_to_selected_workspace(self):
        app = AppTest.from_string(
            "from application import dashboard\n"
            "dashboard._initialize_session()\n"
            "dashboard._render_header_tabs()\n"
        )
        app.run(timeout=10)
        self.assertFalse(app.exception)
        self.assertEqual(
            app.segmented_control[0].options,
            [
                "Portfolio",
                "Positions",
                "Explore",
                "Cart (0)",
            ],
        )

        app.segmented_control[0].set_value("Explore").run(timeout=10)
        self.assertFalse(app.exception)
        self.assertEqual(app.segmented_control[1].value, "Equities")
        self.assertEqual(
            app.segmented_control[1].options,
            ["Equities", "Debts", "F&O", "Mutual Funds"],
        )
        app.segmented_control[1].set_value("Debts").run(timeout=10)
        self.assertFalse(app.exception)
        self.assertEqual(app.session_state["app_navigation"], "Debts")

    def test_removed_workspace_pages_show_new_coming_soon_placeholder(self):
        app = AppTest.from_string(
            "from application import dashboard\n"
            "dashboard._initialize_session()\n"
            "for workspace in ('Trades', 'Debts', 'F&O', 'Mutual Funds'):\n"
            "    dashboard._render_asset_workspace(workspace, broker_connected=False)\n"
        )
        app.run(timeout=10)

        self.assertFalse(app.exception)
        self.assertEqual(
            [item.value for item in app.info],
            ["Coming soon."] * 4,
        )

    def test_stale_navigation_values_fall_back_without_crashing(self):
        app = AppTest.from_string(
            "from application import dashboard\n"
            "dashboard._initialize_session()\n"
            "dashboard.st.session_state['app_navigation'] = 'asset1'\n"
            "dashboard._render_header_tabs()\n"
            "dashboard._render_asset_workspace('asset1', broker_connected=False)\n"
        )
        app.run(timeout=10)

        self.assertFalse(app.exception)
        self.assertEqual(app.segmented_control[0].value, "Portfolio")


if __name__ == "__main__":
    unittest.main()
