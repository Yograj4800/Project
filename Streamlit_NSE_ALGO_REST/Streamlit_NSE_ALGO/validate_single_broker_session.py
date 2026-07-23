from __future__ import annotations

import ast
import threading
import time
from pathlib import Path
from unittest.mock import patch

import api_helper


ROOT = Path(__file__).resolve().parent


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


class _FakeSmartConnect:
    generate_session_calls = 0
    generate_token_calls = 0
    instances = []
    lock = threading.Lock()
    sleep_seconds = 0.0
    fail_with = None

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.session = type("Session", (), {"trust_env": True, "proxies": {}})()
        self.reqsession = self.session
        self._feed_token = "feed-token"
        with self.lock:
            self.__class__.instances.append(self)

    @classmethod
    def reset(cls) -> None:
        cls.generate_session_calls = 0
        cls.generate_token_calls = 0
        cls.instances = []
        cls.sleep_seconds = 0.0
        cls.fail_with = None

    def generateSession(self, client_id: str, pin: str, totp: str):
        time.sleep(self.__class__.sleep_seconds)
        with self.lock:
            self.__class__.generate_session_calls += 1
            call_no = self.__class__.generate_session_calls
        if self.__class__.fail_with is not None:
            raise RuntimeError(self.__class__.fail_with)
        return {
            "status": True,
            "message": "ok",
            "data": {
                "jwtToken": f"jwt-{call_no}",
                "refreshToken": f"refresh-{call_no}",
            },
        }

    def generateToken(self, refresh_token: str):
        with self.lock:
            self.__class__.generate_token_calls += 1
        return {"status": True, "data": {"jwtToken": f"{refresh_token}-jwt"}}

    def getfeedToken(self):
        return self._feed_token


class _FakePyotpToken:
    def now(self) -> str:
        return "123456"


class _FakePyotpModule:
    @staticmethod
    def TOTP(secret: str):
        return _FakePyotpToken()


class _PatchedManager:
    def __enter__(self):
        _FakeSmartConnect.reset()

        def _fake_refresh():
            api_helper.API_KEY = "api-key"
            api_helper.CLIENT_ID = "client-id"
            api_helper.PIN = "1234"
            api_helper.TOTP_SECRET = "totp-secret"
            return {
                "API_KEY": api_helper.API_KEY,
                "CLIENT_ID": api_helper.CLIENT_ID,
                "PIN": api_helper.PIN,
                "TOTP_SECRET": api_helper.TOTP_SECRET,
            }

        self._patches = [
            patch.object(api_helper, "SMARTAPI_AVAILABLE", True),
            patch.object(api_helper, "SmartConnect", _FakeSmartConnect, create=True),
            patch.object(api_helper, "pyotp", _FakePyotpModule, create=True),
            patch.object(api_helper, "refresh_runtime_credentials", side_effect=_fake_refresh),
        ]
        for item in self._patches:
            item.start()
        self.manager = api_helper._SessionManager()
        return self.manager

    def __exit__(self, exc_type, exc, tb):
        for item in reversed(self._patches):
            item.stop()


def test_basic_reuse() -> None:
    with _PatchedManager() as manager:
        first = manager.get(reason="startup", consumer="Dashboard")
        _assert(first is not None, "Initial broker login should succeed")
        for _ in range(10):
            reused = manager.get(reason="rerun", consumer="Dashboard")
            _assert(reused is first, "Subsequent get() calls should reuse the same client")
        health = manager.get_session_health()
        _assert(_FakeSmartConnect.generate_session_calls == 1, "generateSession should run once during normal reuse")
        _assert(health["login_count"] == 1, "login_count should remain 1")
        _assert(health["session_generation"] == 1, "session_generation should remain 1")


def test_concurrent_requests_single_flight() -> None:
    with _PatchedManager() as manager:
        _FakeSmartConnect.sleep_seconds = 0.15
        results = []

        def _worker():
            results.append(manager.get(reason="concurrent", consumer="MarketCache"))

        threads = [threading.Thread(target=_worker) for _ in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        _assert(_FakeSmartConnect.generate_session_calls == 1, "Concurrent callers should trigger one generateSession call")
        _assert(all(item is results[0] for item in results), "All callers should receive the same client instance")
        _assert(results[0] is not None, "Concurrent callers should not receive a partial or missing session")


def test_non_auth_failures_preserve_session() -> None:
    with _PatchedManager() as manager:
        manager.get(reason="startup", consumer="Dashboard")
        before = manager.get_session_health()
        for err in [
            TimeoutError("connection timed out"),
            RuntimeError("Too many requests"),
            RuntimeError("WebSocket disconnected"),
            RuntimeError("stale tick"),
            RuntimeError("invalid instrument"),
            RuntimeError("not found"),
            RuntimeError("missing candle response"),
            RuntimeError("weird unknown failure"),
        ]:
            manager.report_auth_failure(err, source="validator", operation="probe")
        after = manager.get_session_health()
        _assert(before["login_count"] == after["login_count"] == 1, "Non-auth failures must not trigger a second login")
        _assert(before["session_generation"] == after["session_generation"] == 1, "Non-auth failures must preserve generation 1")
        _assert(after["client_available"], "Non-auth failures must preserve the existing client")


def test_confirmed_auth_failure_triggers_one_controlled_reauth() -> None:
    with _PatchedManager() as manager:
        manager.get(reason="startup", consumer="Dashboard")
        classification = manager.report_auth_failure(
            RuntimeError("invalid token: jwt expired"),
            source="validator",
            operation="ltpData",
        )
        health = manager.get_session_health()
        _assert(classification == "AUTH_INVALID", "Invalid token should classify as AUTH_INVALID")
        _assert(_FakeSmartConnect.generate_session_calls == 2, "Confirmed auth failure should trigger exactly one reauthentication login")
        _assert(health["session_generation"] == 2, "Session generation should advance to 2 after controlled reauth")
        _assert(health["login_count"] == 2, "Login count should advance to 2 after controlled reauth")


def test_simultaneous_auth_invalid_reports_single_reauth() -> None:
    with _PatchedManager() as manager:
        manager.get(reason="startup", consumer="Dashboard")
        _FakeSmartConnect.sleep_seconds = 0.15
        classifications = []

        def _worker():
            classifications.append(
                manager.report_auth_failure(
                    RuntimeError("invalid token during ltpData"),
                    source="validator",
                    operation="ltpData",
                )
            )

        threads = [threading.Thread(target=_worker) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        _assert(all(item == "AUTH_INVALID" for item in classifications), "All concurrent auth-invalid reports should classify consistently")
        _assert(_FakeSmartConnect.generate_session_calls == 2, "Multiple simultaneous auth-invalid reports should cause one controlled reauth")


def test_reauth_failure_respects_cooldown() -> None:
    with _PatchedManager() as manager:
        manager.get(reason="startup", consumer="Dashboard")
        _FakeSmartConnect.fail_with = "invalid token during reauth"
        manager.report_auth_failure(RuntimeError("invalid token"), source="validator", operation="ltpData")
        first_failure_calls = _FakeSmartConnect.generate_session_calls
        manager.report_auth_failure(RuntimeError("invalid token"), source="validator", operation="ltpData")
        second_failure_calls = _FakeSmartConnect.generate_session_calls
        health = manager.get_session_health()
        _assert(first_failure_calls == 2, "The first confirmed auth failure should attempt one reauth login")
        _assert(second_failure_calls == 2, "Immediate repeated auth failures should respect the cooldown and avoid a tight login loop")
        _assert(health["session_generation"] == 1, "Failed reauth should not advance the generation")


def test_ui_and_mobile_lifecycle_do_not_relogin_without_auth_failure() -> None:
    with _PatchedManager() as manager:
        manager.get(reason="startup", consumer="Dashboard")
        for consumer in ("DashboardRerun", "Fragment", "MobileOpen", "MobileRefresh", "SecondBrowser"):
            manager.get(reason=consumer.lower(), consumer=consumer)
        result = manager.diagnose_reconnect(source="mobile", operation="BROKER_RECONNECT")
        health = manager.get_session_health()
        _assert(result["action"] == "preserved", "Mobile reconnect without auth failure should preserve the session")
        _assert(health["login_count"] == 1, "UI/mobile lifecycle events must not increase login_count")
        _assert(health["session_generation"] == 1, "UI/mobile lifecycle events must preserve generation 1")


def test_same_manager_shared_by_consumers() -> None:
    with _PatchedManager() as manager:
        dashboard_client = manager.get(reason="startup", consumer="Dashboard")
        market_cache_client = manager.get(reason="market_cache", consumer="MarketCache")
        guardian_client = manager.get(reason="guardian", consumer="Guardian")
        _assert(dashboard_client is market_cache_client is guardian_client, "Dashboard, MarketCache, and Guardian should share the same client")


def test_validator_works_when_dependencies_are_initially_absent() -> None:
    had_smartconnect = hasattr(api_helper, "SmartConnect")
    had_pyotp = hasattr(api_helper, "pyotp")
    original_smartconnect = getattr(api_helper, "SmartConnect", None)
    original_pyotp = getattr(api_helper, "pyotp", None)
    try:
        if had_smartconnect:
            delattr(api_helper, "SmartConnect")
        if had_pyotp:
            delattr(api_helper, "pyotp")
        with _PatchedManager() as manager:
            client = manager.get(reason="startup", consumer="ValidatorPortability")
            _assert(client is not None, "Validator should be able to patch missing SmartConnect/pyotp attributes")
            _assert(_FakeSmartConnect.generate_session_calls == 1, "Portable validator should still perform one mocked login")
    finally:
        if had_smartconnect:
            setattr(api_helper, "SmartConnect", original_smartconnect)
        elif hasattr(api_helper, "SmartConnect"):
            delattr(api_helper, "SmartConnect")
        if had_pyotp:
            setattr(api_helper, "pyotp", original_pyotp)
        elif hasattr(api_helper, "pyotp"):
            delattr(api_helper, "pyotp")


def test_source_guardrails() -> None:
    allowed_generate_session = {("api_helper.py", "_do_login")}
    allowed_smart_connect = {("api_helper.py", "_do_login")}
    allowed_invalidations = {
        ("api_helper.py", "save_broker_credentials"),
        ("api_helper.py", "clear_broker_credentials"),
        ("api_helper.py", "desktop_prepare_shutdown"),
    }

    for path in ROOT.glob("*.py"):
        if path.name.startswith("validate_") or path.name == "test_connection.py":
            continue
        source = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source)
        func_stack = []

        class _Visitor(ast.NodeVisitor):
            def visit_FunctionDef(self, node):
                func_stack.append(node.name)
                self.generic_visit(node)
                func_stack.pop()

            def visit_Call(self, node):
                current_func = func_stack[-1] if func_stack else "<module>"
                if isinstance(node.func, ast.Name) and node.func.id == "SmartConnect":
                    _assert((path.name, current_func) in allowed_smart_connect, f"SmartConnect() is only allowed inside the broker session manager, found in {path.name}:{current_func}")
                if isinstance(node.func, ast.Attribute) and node.func.attr == "generateSession":
                    _assert((path.name, current_func) in allowed_generate_session, f"generateSession() is only allowed inside the broker session manager, found in {path.name}:{current_func}")
                if isinstance(node.func, ast.Attribute) and node.func.attr == "invalidate":
                    base = getattr(node.func.value, "id", None)
                    if base == "_SESSION":
                        _assert((path.name, current_func) in allowed_invalidations, f"_SESSION.invalidate() is only allowed in intentional ownership paths, found in {path.name}:{current_func}")
                self.generic_visit(node)

        _Visitor().visit(tree)
        _assert('except Exception:\n        _SESSION.invalidate()' not in source, f"Generic exceptions must not invalidate broker auth in {path.name}")
        _assert('except Exception:\r\n        _SESSION.invalidate()' not in source, f"Generic exceptions must not invalidate broker auth in {path.name}")
        if path.name == "dashboard.py":
            _assert('api_helper.force_reconnect(source="mobile", operation="BROKER_RECONNECT")' in source, "Mobile broker reconnect should route through the broker session manager diagnosis path")


def main() -> None:
    test_basic_reuse()
    test_concurrent_requests_single_flight()
    test_non_auth_failures_preserve_session()
    test_confirmed_auth_failure_triggers_one_controlled_reauth()
    test_simultaneous_auth_invalid_reports_single_reauth()
    test_reauth_failure_respects_cooldown()
    test_ui_and_mobile_lifecycle_do_not_relogin_without_auth_failure()
    test_same_manager_shared_by_consumers()
    test_validator_works_when_dependencies_are_initially_absent()
    test_source_guardrails()
    print("validate_single_broker_session.py: PASS")


if __name__ == "__main__":
    main()
