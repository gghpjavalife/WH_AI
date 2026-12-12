"""Fail-closed isolation for application tests."""

from __future__ import annotations

import importlib
import ipaddress
import os
import secrets
import socket
import sys
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest
from cryptography.fernet import Fernet


_BLOCKED_NETWORK_ATTEMPTS: list[str] = []
_NETWORK_PATCHERS = []


def _record_blocked_network_attempt(destination: Any) -> None:
    rendered = str(destination)
    _BLOCKED_NETWORK_ATTEMPTS.append(rendered)
    raise AssertionError("Blocked a non-loopback network operation.")


def _assert_loopback_host(host: Any, *, allow_bind_address: bool = False) -> None:
    if allow_bind_address and host in (None, ""):
        return
    if str(host).casefold() == "localhost":
        return
    try:
        address = ipaddress.ip_address(str(host).split("%", 1)[0])
    except ValueError:
        _record_blocked_network_attempt(host)
        return
    if not address.is_loopback:
        _record_blocked_network_attempt(host)


_original_connect = socket.socket.connect
_original_connect_ex = socket.socket.connect_ex
_original_sendto = socket.socket.sendto
_original_getaddrinfo = socket.getaddrinfo
_original_gethostbyname = socket.gethostbyname
_original_gethostbyname_ex = socket.gethostbyname_ex
_original_gethostbyaddr = socket.gethostbyaddr
_original_getnameinfo = socket.getnameinfo


def _guarded_connect(sock, address):
    if sock.family != getattr(socket, "AF_UNIX", object()):
        host = address[0] if isinstance(address, tuple) and address else address
        _assert_loopback_host(host)
    return _original_connect(sock, address)


def _guarded_connect_ex(sock, address):
    if sock.family != getattr(socket, "AF_UNIX", object()):
        host = address[0] if isinstance(address, tuple) and address else address
        _assert_loopback_host(host)
    return _original_connect_ex(sock, address)


def _guarded_sendto(sock, data, *args):
    if sock.family != getattr(socket, "AF_UNIX", object()):
        address = args[-1] if args else None
        host = address[0] if isinstance(address, tuple) and address else address
        _assert_loopback_host(host)
    return _original_sendto(sock, data, *args)


def _guarded_getaddrinfo(host, port, *args, **kwargs):
    _assert_loopback_host(host, allow_bind_address=True)
    return _original_getaddrinfo(host, port, *args, **kwargs)


def _guarded_gethostbyname(host):
    _assert_loopback_host(host)
    return _original_gethostbyname(host)


def _guarded_gethostbyname_ex(host):
    _assert_loopback_host(host)
    return _original_gethostbyname_ex(host)


def _guarded_gethostbyaddr(address):
    _assert_loopback_host(address)
    return _original_gethostbyaddr(address)


def _guarded_getnameinfo(sockaddr, flags):
    host = sockaddr[0] if isinstance(sockaddr, tuple) and sockaddr else sockaddr
    _assert_loopback_host(host)
    return _original_getnameinfo(sockaddr, flags)


def _reject_smartapi_get(*args, **kwargs):
    raise AssertionError("Unexpected SmartAPI GET request during tests.")


def _install_network_guard() -> None:
    for target, attribute, replacement in (
        (socket.socket, "connect", _guarded_connect),
        (socket.socket, "connect_ex", _guarded_connect_ex),
        (socket.socket, "sendto", _guarded_sendto),
        (socket, "getaddrinfo", _guarded_getaddrinfo),
        (socket, "gethostbyname", _guarded_gethostbyname),
        (socket, "gethostbyname_ex", _guarded_gethostbyname_ex),
        (socket, "gethostbyaddr", _guarded_gethostbyaddr),
        (socket, "getnameinfo", _guarded_getnameinfo),
    ):
        patcher = patch.object(target, attribute, replacement)
        patcher.start()
        _NETWORK_PATCHERS.append(patcher)


def _bootstrap_smartapi_without_network() -> None:
    module_name = "SmartApi.smartConnect"
    if module_name in __import__("sys").modules:
        raise RuntimeError(
            "SmartAPI was imported before the test network guard was installed."
        )

    response = SimpleNamespace(text="127.0.0.1")
    with (
        patch("requests.get", return_value=response) as mocked_get,
        patch("socket.gethostbyname", return_value="127.0.0.1"),
    ):
        smartapi_module = importlib.import_module(module_name)
    mocked_get.assert_called_once_with("https://api.ipify.org")
    smartapi_module.get = _reject_smartapi_get


_install_network_guard()
_bootstrap_smartapi_without_network()


def pytest_unconfigure(config) -> None:
    for patcher in reversed(_NETWORK_PATCHERS):
        patcher.stop()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


@dataclass
class AppTestIsolation:
    temporary_root: Path
    database_path: Path
    settings: object
    home_turso_is_configured: Mock
    scanner_meta: dict
    stage0_snapshot: dict
    blocked_attempts_at_start: int
    database_paths: list[Path]
    fail_fast_turso_calls: list[Mock]

    def assert_no_external_network_attempts(self) -> None:
        attempts = _BLOCKED_NETWORK_ATTEMPTS[self.blocked_attempts_at_start :]
        assert not attempts, (
            "The application attempted non-loopback network access: "
            + ", ".join(attempts)
        )


@pytest.fixture
def app_test_isolation(request, tmp_path):
    """Isolate a full-app AppTest from external services and persistent storage."""
    module_names = (
        "services.database",
        "services.user_settings",
        "security.oauth",
        "security.credentials",
        "storage.factory",
        "storage.sqlite_provider",
        "services.cloud",
        "services.stage_cache",
        "services.home_holdings_cache",
        "services.stage0_bootstrap",
        "services.stage0_history_sync",
        "services.stage1_live_pulse",
        "services.stage3_lazy_enrichment",
        "services.stage4_ai_thesis",
        "features.home.workspace",
        "features.equities.pipeline",
        "features.equities.scan_table",
        "application.dashboard",
    )
    modules_loaded_before = set(sys.modules)

    def remove_new_application_modules():
        for name in reversed(module_names):
            if name in modules_loaded_before:
                continue
            loaded_module = sys.modules.pop(name, None)
            parent_name, _, child_name = name.rpartition(".")
            parent = sys.modules.get(parent_name)
            if (
                loaded_module is not None
                and parent is not None
                and getattr(parent, child_name, None) is loaded_module
            ):
                delattr(parent, child_name)

    request.addfinalizer(remove_new_application_modules)
    temporary_root = Path(tempfile.gettempdir()).resolve()
    database_path = (tmp_path / "app-test.sqlite3").resolve()
    assert _is_within(database_path, temporary_root)
    assert not database_path.exists()

    database_key = secrets.token_hex(32)
    credential_key = Fernet.generate_key().decode("ascii")
    environment = {
        "WEALTH_HOME_OAUTH_DB": str(database_path),
        "WEALTH_HOME_DB_ENCRYPTION_KEY": database_key,
        "OAUTH_CREDENTIAL_ENCRYPTION_KEY": credential_key,
        "TURSO_PRIMARY_DB_URL": "",
        "TURSO_AUTH_TOKEN": "",
        "RESEND_API_KEY": "",
        "RESEND_SENDER": "",
        "WEALTH_HOME_REQUIRE_LOGIN": "false",
    }

    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, environment))
        core_config = importlib.import_module("core.config")
        test_settings = replace(
            core_config.settings,
            oauth_database_path=str(database_path),
            database_encryption_key=database_key,
            oauth_credential_encryption_key=credential_key,
            turso_primary_db_url="",
            turso_auth_token="",
            resend_api_key="",
            resend_sender="",
            require_login=False,
        )
        stack.enter_context(patch.object(core_config, "settings", test_settings))
        stack.enter_context(patch.object(core_config, "_secret_values", {}))

        configuration = importlib.import_module("application.configuration")
        stack.enter_context(
            patch.object(configuration, "initialize_configuration", return_value=None)
        )

        modules = {
            name: importlib.import_module(name) for name in module_names
        }
        for name in (
            "services.database",
            "services.user_settings",
            "security.oauth",
            "security.credentials",
            "storage.sqlite_provider",
            "application.dashboard",
        ):
            stack.enter_context(
                patch.object(modules[name], "settings", test_settings)
            )
        stack.enter_context(
            patch.object(modules["storage.factory"], "runtime_settings", test_settings)
        )
        stack.enter_context(
            patch.object(
                modules["storage.factory"], "is_browser_runtime", return_value=False
            )
        )
        stack.enter_context(
            patch.object(
                modules["security.oauth"],
                "_database_path",
                return_value=database_path,
            )
        )

        scanner_meta = {
            "active_batch_id": "baseline-test-batch",
            "published_at_ist": "2026-12-12 09:00:00+05:30",
            "total_symbols": 1,
        }
        stage0_snapshot = {
            "server_epoch": 1,
            "updated_at": 1.0,
            "universe_updated_at": 1.0,
            "macro_updated_at": 1.0,
            "universe": [
                {
                    "symbol": "RELIANCE",
                    "trading_symbol": "RELIANCE",
                    "name": "Reliance Industries",
                    "segment": "NSE_EQ",
                    "isin": "INE002A01018",
                    "instrument_key": "NSE_EQ|INE002A01018",
                }
            ],
            "macro": {},
        }

        fail_fast_turso_calls = []

        def guarded_turso_call(*_args, **_kwargs):
            raise AssertionError("Unexpected Turso operation during AppTest.")

        for module_name, attribute in (
            ("application.dashboard", "clear_legacy_dynamic_brokers"),
            ("services.cloud", "_turso_post"),
            ("services.stage_cache", "execute_turso_query"),
            ("services.home_holdings_cache", "execute_turso_query"),
            ("features.equities.pipeline", "request_stage0_refresh"),
        ):
            guard = Mock(side_effect=guarded_turso_call)
            fail_fast_turso_calls.append(guard)
            stack.enter_context(
                patch.object(modules[module_name], attribute, guard)
            )

        dashboard_turso = Mock(return_value=False)
        stack.enter_context(
            patch.object(
                modules["application.dashboard"],
                "turso_is_configured",
                dashboard_turso,
            )
        )
        home_turso = Mock(return_value=False)
        stack.enter_context(
            patch.object(
                modules["features.home.workspace"],
                "turso_is_configured",
                home_turso,
            )
        )
        home_meta = Mock(return_value=scanner_meta)
        stack.enter_context(
            patch.object(
                modules["features.home.workspace"],
                "read_equity_scanner_meta",
                home_meta,
            )
        )

        for module_name in (
            "services.cloud",
            "services.home_holdings_cache",
            "features.equities.pipeline",
            "services.stage_cache",
            "services.stage0_bootstrap",
            "services.stage0_history_sync",
            "services.stage1_live_pulse",
            "services.stage3_lazy_enrichment",
            "services.stage4_ai_thesis",
        ):
            stack.enter_context(
                patch.object(
                    modules[module_name], "turso_is_configured", return_value=False
                )
            )
        stack.enter_context(
            patch.object(
                modules["services.home_holdings_cache"],
                "read_equity_scanner_meta",
                return_value=scanner_meta,
            )
        )
        stack.enter_context(
            patch.object(
                modules["features.equities.pipeline"],
                "read_equity_scanner_meta",
                return_value=scanner_meta,
            )
        )
        stack.enter_context(
            patch.object(
                modules["features.equities.pipeline"],
                "read_stage0_cache",
                return_value=stage0_snapshot,
            )
        )
        stack.enter_context(
            patch.object(
                modules["features.equities.pipeline"],
                "read_equity_scanner_snapshot",
                return_value=None,
            )
        )
        stack.enter_context(
            patch.object(
                modules["features.equities.pipeline"],
                "read_equity_scanner_features",
                return_value=[],
            )
        )
        stack.enter_context(
            patch.object(
                modules["features.equities.scan_table"],
                "_COMPONENT",
                Mock(),
            )
        )

        database_module = modules["services.database"]
        sqlite_provider = modules["storage.sqlite_provider"]
        original_connect_database = database_module.connect_database
        database_paths = []

        def guarded_connect_database(path=None, *args, **kwargs):
            resolved_path = Path(
                path or test_settings.oauth_database_path
            ).expanduser().resolve()
            assert _is_within(resolved_path, temporary_root), (
                "Refusing SQLCipher access outside temporary storage."
            )
            if resolved_path not in database_paths:
                assert not resolved_path.exists(), (
                    "Refusing to open a pre-existing SQLCipher database."
                )
            database_paths.append(resolved_path)
            return original_connect_database(resolved_path, *args, **kwargs)

        stack.enter_context(
            patch.object(
                database_module, "connect_database", guarded_connect_database
            )
        )
        stack.enter_context(
            patch.object(
                sqlite_provider, "connect_database", guarded_connect_database
            )
        )

        settings_modules = (
            core_config,
            modules["services.database"],
            modules["services.user_settings"],
            modules["security.oauth"],
            modules["security.credentials"],
            modules["storage.factory"],
            modules["storage.sqlite_provider"],
            modules["application.dashboard"],
        )
        for module in settings_modules:
            configured: Any = getattr(module, "settings", None)
            if configured is not None:
                configured_path = Path(configured.oauth_database_path).resolve()
                assert _is_within(configured_path, temporary_root), (
                    "An AppTest database setting points outside temporary storage."
                )

        isolation = AppTestIsolation(
            temporary_root=temporary_root,
            database_path=database_path,
            settings=test_settings,
            home_turso_is_configured=home_turso,
            scanner_meta=scanner_meta,
            stage0_snapshot=stage0_snapshot,
            blocked_attempts_at_start=len(_BLOCKED_NETWORK_ATTEMPTS),
            database_paths=database_paths,
            fail_fast_turso_calls=fail_fast_turso_calls,
        )
        request.instance.app_test_isolation = isolation
        try:
            yield isolation
        finally:
            isolation.assert_no_external_network_attempts()
            for guard in fail_fast_turso_calls:
                guard.assert_not_called()
            assert database_paths, "The AppTest did not exercise isolated SQLCipher storage."
            assert all(
                _is_within(path, temporary_root) for path in database_paths
            )
