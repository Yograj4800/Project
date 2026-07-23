from __future__ import annotations

import time
from contextlib import contextmanager
from datetime import datetime

import api_helper
import authority_engine


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


class _FakeFeed:
    def is_connected(self) -> bool:
        return True

    def is_running(self) -> bool:
        return True

    def last_tick_age(self):
        return 0.8

    def get_subscription_snapshots(self, symbols):
        return {
            str(symbol).upper(): {
                "requested": True,
                "subscribed": True,
                "ws_tick_age": 0.8,
            }
            for symbol in (symbols or ["NIFTY 50"])
        }


@contextmanager
def _session_fixture():
    session = api_helper._SESSION
    circuit = api_helper._CIRCUIT
    saved = {
        "api": session._api,
        "login_time": session._login_time,
        "auth_token": session._auth_token,
        "refresh_token": session._refresh_token,
        "feed_token": session._feed_token,
        "auth_state": session._auth_state,
        "session_generation": session._session_generation,
        "login_count": session._login_count,
        "last_auth_success": session._last_auth_success,
        "last_auth_failure": session._last_auth_failure,
        "last_reauth_reason": session._last_reauth_reason,
        "connection": dict(api_helper._CONNECTION_STATUS),
        "live_feed": api_helper.LIVE_FEED,
        "failures": circuit._failures,
        "open_until": circuit._open_until,
        "offline": circuit._offline,
        "offline_until": circuit._offline_until,
        "threshold": circuit.FAILURE_THRESHOLD,
    }
    try:
        session._api = object()
        session._login_time = datetime.now()
        session._auth_token = "jwt-token"
        session._refresh_token = "refresh-token"
        session._feed_token = "feed-token"
        session._auth_state = "AUTHENTICATED"
        session._session_generation = 1
        session._login_count = 1
        session._last_auth_success = datetime.now().isoformat(timespec="seconds")
        session._last_auth_failure = None
        session._last_reauth_reason = None
        session._update_connection_status_locked()
        api_helper._CONNECTION_STATUS["state"] = "connected"
        api_helper._CONNECTION_STATUS["message"] = "Connected as validator"
        api_helper._CONNECTION_STATUS["rest_state"] = "HEALTHY"
        api_helper._CONNECTION_STATUS["history_state"] = "READY"
        api_helper.LIVE_FEED = _FakeFeed()
        circuit._failures = 0
        circuit._open_until = 0.0
        circuit._offline = False
        circuit._offline_until = 0.0
        circuit.FAILURE_THRESHOLD = 1
        yield
    finally:
        session._api = saved["api"]
        session._login_time = saved["login_time"]
        session._auth_token = saved["auth_token"]
        session._refresh_token = saved["refresh_token"]
        session._feed_token = saved["feed_token"]
        session._auth_state = saved["auth_state"]
        session._session_generation = saved["session_generation"]
        session._login_count = saved["login_count"]
        session._last_auth_success = saved["last_auth_success"]
        session._last_auth_failure = saved["last_auth_failure"]
        session._last_reauth_reason = saved["last_reauth_reason"]
        api_helper._CONNECTION_STATUS.clear()
        api_helper._CONNECTION_STATUS.update(saved["connection"])
        api_helper.LIVE_FEED = saved["live_feed"]
        circuit._failures = saved["failures"]
        circuit._open_until = saved["open_until"]
        circuit._offline = saved["offline"]
        circuit._offline_until = saved["offline_until"]
        circuit.FAILURE_THRESHOLD = saved["threshold"]


def test_rate_limit_preserves_session_and_reasons() -> None:
    with _session_fixture():
        result, err = api_helper._safe_call(
            lambda: {"status": True, "message": "Access denied because of exceeding access rate"},
            context="getCandleData",
            category=api_helper._HISTORY_REST_CATEGORY,
            max_retries=1,
        )
        _assert(result is None, "Rate-limited history call should not return data")
        _assert("access" in str(err).lower(), "Rate-limited history call should surface the broker message")

        health = api_helper.get_connection_health_snapshot()
        session_health = api_helper.get_broker_session_health()
        ws_health = api_helper.get_websocket_health(["NIFTY 50"])

        _assert(health["rest_state"] == "RATE_LIMITED", "REST state should move to RATE_LIMITED")
        _assert(bool(health["rest_circuit_open"]), "REST circuit should open after a rate-limit event")
        _assert(session_health["auth_state"] in {"AUTHENTICATED", "AUTH_UNCONFIRMED"}, "Auth state must stay valid")
        _assert(session_health["session_generation"] == 1, "Session generation must remain unchanged")
        _assert(session_health["login_count"] == 1, "Login count must remain unchanged")
        _assert(api_helper.session_is_valid(session_health), "Session validity must come from auth health, not REST state")
        _assert(ws_health["connected"], "WebSocket should remain connected")
        _assert(ws_health["fresh"], "WebSocket should remain fresh")
        _assert(session_health["last_reauth_reason"] in (None, ""), "Rate limiting must not request reauthentication")

        system = authority_engine.build_system_risk_snapshot(
            broker_status="CONNECTED",
            websocket_status="LIVE",
            market_data_status="HEALTHY",
            candle_status="STALE",
            strategy_engine_age=1.0,
            circuit_breaker_state="OPEN",
            recovery_state="PAUSED",
            guardian_watchdog_state="RUNNING",
            db_health="OK",
            last_tick_age=0.8,
            required_symbol_freshness=5.0,
            session_valid=True,
            auth_valid=True,
            websocket_connected=True,
            websocket_fresh=True,
            rest_state=health["rest_state"],
            rest_rate_limited=True,
            history_state=health["history_state"],
            startup_in_progress=False,
            startup_phase="READY",
        )
        decision = authority_engine.decide_global_authority(
            global_mode=authority_engine.GlobalAuthorityMode.SELECTIVE.value,
            portfolio=authority_engine.PortfolioRiskSnapshot(),
            system=system,
            ranked_trades=[],
            config=authority_engine.GlobalAuthorityConfig(),
            previous_state=authority_engine.GlobalAuthorityState.NORMAL.value,
            machine_context=authority_engine.GlobalAuthorityMachineContext().to_dict(),
        )
        reason = str(decision.entry_gate_reason or "")
        _assert("session_invalid" not in reason, "Authority must not classify REST rate limiting as session_invalid")
        _assert("broker_unhealthy" not in reason, "Authority must not classify REST rate limiting as broker_unhealthy")
        _assert("history_warmup_paused" in reason, "Authority should use the history warmup pause reason")


def test_cooldown_expiry_allows_one_retry() -> None:
    with _session_fixture():
        api_helper._CIRCUIT.FAILURE_THRESHOLD = 1
        api_helper._safe_call(
            lambda: {"status": True, "message": "Access denied because of exceeding access rate"},
            context="getCandleData",
            category=api_helper._HISTORY_REST_CATEGORY,
            max_retries=1,
        )
        api_helper._CIRCUIT._open_until = time.time() - 1
        result, err = api_helper._safe_call(
            lambda: {"status": True, "data": [["2026-07-17 09:15", 1, 1, 1, 1, 1]]},
            context="getCandleData",
            category=api_helper._HISTORY_REST_CATEGORY,
            max_retries=1,
        )
        _assert(err is None, "A coordinated retry should be allowed after cooldown expiry")
        _assert(result is not None, "Cooldown expiry should allow one retry to proceed")
        _assert(api_helper.get_connection_health_snapshot()["rest_state"] == "HEALTHY", "REST state should recover after a successful retry")


if __name__ == "__main__":
    test_rate_limit_preserves_session_and_reasons()
    test_cooldown_expiry_allows_one_retry()
    print("validate_rest_health_separation.py: OK")
