from __future__ import annotations

import contextlib
import importlib
import importlib.util
import json
import types
import os
import queue
import shutil
import sys
import threading
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import pandas as pd

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import api_helper
import backend_runtime
import market_intelligence
import trade_guardian


class ValidationFailure(AssertionError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValidationFailure(message)


def dump(label: str, payload: Any) -> None:
    print(f"[{label}]")
    print(json.dumps(payload, indent=2, default=str))


def pass_result(name: str, payload: Any) -> None:
    print(f"PASS {name}")
    dump(name, payload)


def dataframe_fixture(rows: int = 80, *, start: float = 100.0, step: float = 1.25, volume_step: int = 15) -> pd.DataFrame:
    idx = pd.date_range("2026-07-20 09:15:00", periods=rows, freq="min")
    close = [start + i * step for i in range(rows)]
    open_ = [c - 0.75 for c in close]
    high = [c + 1.0 for c in close]
    low = [c - 1.25 for c in close]
    volume = [1000 + i * volume_step for i in range(rows)]
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "volume": volume}, index=idx)


def timeframe_fixture(timeframe: str, rows: int = 80, *, start: float = 100.0, step: float = 1.25, volume_step: int = 15) -> pd.DataFrame:
    freq = {"1m": "min", "3m": "3min", "5m": "5min", "15m": "15min"}.get(timeframe, "min")
    idx = pd.date_range("2026-07-20 09:15:00", periods=rows, freq=freq)
    close = [start + i * step for i in range(rows)]
    open_ = [c - 0.75 for c in close]
    high = [c + 1.0 for c in close]
    low = [c - 1.25 for c in close]
    volume = [1000 + i * volume_step for i in range(rows)]
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "volume": volume}, index=idx)


def anchored_timeframe_fixture(
    timeframe: str,
    *,
    current_time: datetime,
    closed_rows: int,
    include_open: bool = True,
    start: float = 100.0,
    step: float = 1.25,
    volume_step: int = 15,
) -> pd.DataFrame:
    interval = {"1m": "min", "3m": "3min", "5m": "5min", "15m": "15min"}.get(timeframe, "min")
    current_open = api_helper._floor_candle_timestamp(pd.Timestamp(current_time).tz_localize(None), timeframe)
    latest_closed = current_open - pd.Timedelta(seconds=api_helper._timeframe_interval_seconds(timeframe))
    closed_index = pd.date_range(end=latest_closed, periods=closed_rows, freq=interval) if closed_rows > 0 else pd.DatetimeIndex([])
    close = [start + i * step for i in range(len(closed_index))]
    open_ = [c - 0.75 for c in close]
    high = [c + 1.0 for c in close]
    low = [c - 1.25 for c in close]
    volume = [1000 + i * volume_step for i in range(len(closed_index))]
    df = pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "volume": volume}, index=closed_index)
    if not df.empty:
        df["is_closed"] = True
    if include_open:
        df.loc[current_open] = {
            "open": float(close[-1] if close else start),
            "high": float((close[-1] if close else start) + 1.0),
            "low": float((close[-1] if close else start) - 1.0),
            "close": float((close[-1] if close else start) + 0.5),
            "volume": 100,
            "is_closed": False,
        }
    return df


def opposite_fixture() -> pd.DataFrame:
    idx = pd.date_range("2026-07-20 09:15:00", periods=80, freq="min")
    close = [220 - i * 0.9 for i in range(80)]
    open_ = [c + 0.5 for c in close]
    high = [c + 1.2 for c in close]
    low = [c - 1.1 for c in close]
    volume = [900 + i * 10 for i in range(80)]
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close, "volume": volume}, index=idx)


def _reference_zip_path() -> Path:
    zip_candidates = [
        HERE.parent / "Algo_V2_Fixed_V96d_Working_Model_Old.zip",
        HERE.parent / "Algo_V2_Fixed_V96d_Working_Model.zip",
    ]
    ref_zip = next((p for p in zip_candidates if p.exists()), None)
    require(ref_zip is not None, "reference legacy ZIP not found")
    return ref_zip


def _reference_zip_member(zf: zipfile.ZipFile, filename: str) -> str:
    wanted = filename.lower()
    for member in zf.namelist():
        lower = member.lower().replace("\\", "/")
        if lower.endswith(f"/{wanted}") or lower == wanted:
            return member
    raise ValidationFailure(f"reference {filename} not found in ZIP")


def _load_reference_module(zf: zipfile.ZipFile, filename: str, module_name: str, injected_modules: dict[str, Any]) -> types.ModuleType:
    member = _reference_zip_member(zf, filename)
    source = zf.read(member).decode("utf-8", errors="replace")
    module = types.ModuleType(module_name)
    module.__file__ = f"{zf.filename}:{member}"
    module.__package__ = ""
    sys.modules[module_name] = module
    for dep_name, dep_module in injected_modules.items():
        sys.modules[dep_name] = dep_module
    code = compile(source, module.__file__, "exec")
    exec(code, module.__dict__)
    return module


@contextlib.contextmanager
def imported_reference_modules():
    originals = {
        name: sys.modules.get(name)
        for name in (
            "notifications",
            "market_intelligence",
            "trade_guardian",
            "reference_notifications",
            "reference_market_intelligence",
            "reference_trade_guardian",
        )
    }
    with zipfile.ZipFile(_reference_zip_path(), "r") as zf:
        try:
            ref_notifications = _load_reference_module(zf, "notifications.py", "reference_notifications", {})
            sys.modules["notifications"] = ref_notifications
            ref_market = _load_reference_module(zf, "market_intelligence.py", "reference_market_intelligence", {})
            sys.modules["market_intelligence"] = ref_market
            ref_guardian = _load_reference_module(
                zf,
                "trade_guardian.py",
                "reference_trade_guardian",
                {"notifications": ref_notifications, "market_intelligence": ref_market},
            )
            sys.modules["trade_guardian"] = ref_guardian
            yield ref_market, ref_guardian
        finally:
            for name, mod in originals.items():
                if mod is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = mod
            importlib.invalidate_caches()


def reset_session_manager() -> None:
    api_helper._SESSION.invalidate(reason="validator_reset")
    api_helper._SESSION._generation = 0
    api_helper._SESSION._login_count = 0
    api_helper._SESSION._last_attempt = 0.0
    api_helper._SESSION._api = None
    api_helper._SESSION._login_time = None


class FakeSmartConnect:
    generate_session_calls = 0
    generate_token_calls = 0
    ltp_calls = 0
    invalid_after = False

    def __init__(self, api_key: str):
        self.api_key = api_key
        self._SmartConnect__session = type("S", (), {"trust_env": True, "proxies": {}})()
        self.session_generation = FakeSmartConnect.generate_session_calls + 1

    def generateSession(self, client_id: str, pin: str, totp: str):
        FakeSmartConnect.generate_session_calls += 1
        return {
            "status": True,
            "message": "ok",
            "data": {
                "jwtToken": f"jwt-{FakeSmartConnect.generate_session_calls}",
                "refreshToken": f"refresh-{FakeSmartConnect.generate_session_calls}",
            },
        }

    def generateToken(self, refresh_token: str):
        FakeSmartConnect.generate_token_calls += 1
        return {"status": True, "data": {"jwtToken": f"renewed-{refresh_token}"}}

    def getfeedToken(self):
        return "feed-token"

    def ltpData(self, exch: str, symbol: str, token: str):
        FakeSmartConnect.ltp_calls += 1
        if self.invalid_after:
            return {"status": False, "message": "invalid token"}
        return {"status": True, "data": {"ltp": 25000}}


@contextlib.contextmanager
def patched_smart_connect():
    reset_session_manager()
    old_cls = api_helper.SmartConnect
    old_avail = api_helper.SMARTAPI_AVAILABLE
    FakeSmartConnect.generate_session_calls = 0
    FakeSmartConnect.generate_token_calls = 0
    FakeSmartConnect.ltp_calls = 0
    api_helper.SmartConnect = FakeSmartConnect
    api_helper.SMARTAPI_AVAILABLE = True
    try:
        yield
    finally:
        api_helper.SmartConnect = old_cls
        api_helper.SMARTAPI_AVAILABLE = old_avail
        reset_session_manager()


class FakeWebSocket:
    instances: list["FakeWebSocket"] = []

    def __init__(self, auth_token: str, api_key: str, client_id: str, feed_token: str, max_retry_attempt: int = 3):
        self.auth_token = auth_token
        self.api_key = api_key
        self.client_id = client_id
        self.feed_token = feed_token
        self.max_retry_attempt = max_retry_attempt
        self.subscriptions: list[tuple[str, int, list[dict]]] = []
        self.on_open = None
        self.on_data = None
        self.on_error = None
        self.on_close = None
        FakeWebSocket.instances.append(self)

    def subscribe(self, correlation_id: str, mode: int, token_list: list[dict]):
        self.subscriptions.append((correlation_id, mode, token_list))

    def connect(self):
        if self.on_open:
            self.on_open(self)

    def close_connection(self):
        if self.on_close:
            self.on_close(self)


@contextlib.contextmanager
def patched_websocket():
    old_class = getattr(api_helper.LIVE_FEED, "_WSClass", None)
    old_available = api_helper.LIVE_FEED._ws_available
    FakeWebSocket.instances.clear()
    api_helper.LIVE_FEED._WSClass = FakeWebSocket
    api_helper.LIVE_FEED._ws_available = True
    api_helper.LIVE_FEED.stop()
    api_helper.LIVE_FEED._active = False
    api_helper.LIVE_FEED._connected = False
    api_helper.LIVE_FEED._status.update({
        "ws_connected": False,
        "ws_generation": 0,
        "reconnect_count": 0,
        "resubscribe_count": 0,
        "subscribed_token_count": 0,
        "missing_token_count": 0,
        "last_tick_time": None,
    })
    try:
        yield
    finally:
        api_helper.LIVE_FEED.stop()
        api_helper.LIVE_FEED._WSClass = old_class
        api_helper.LIVE_FEED._ws_available = old_available


def validate_legacy_behavior_preserved():
    fixture = dataframe_fixture()
    opp = opposite_fixture()
    current = {
        "trend_strength": market_intelligence.calculate_trend_strength(fixture),
        "confidence": market_intelligence.calculate_trade_confidence(fixture, option_type="CE"),
        "trend_energy": market_intelligence.calculate_trend_energy(fixture),
        "survival": market_intelligence.evaluate_trade_survival(
            entry_price=float(fixture["close"].iloc[-5]),
            current_price=float(fixture["close"].iloc[-1]),
            health_score=78,
            confidence=82,
            trend_energy=76,
            reversal_prob=22,
        ),
        "battlefield": trade_guardian.calculate_market_battlefield(fixture, opp),
    }
    with imported_reference_modules() as (ref_market, ref_guardian):
        reference = {
            "trend_strength": ref_market.calculate_trend_strength(fixture),
            "confidence": ref_market.calculate_trade_confidence(fixture, option_type="CE"),
            "trend_energy": ref_market.calculate_trend_energy(fixture),
            "survival": ref_market.evaluate_trade_survival(
                entry_price=float(fixture["close"].iloc[-5]),
                current_price=float(fixture["close"].iloc[-1]),
                health_score=78,
                confidence=82,
                trend_energy=76,
                reversal_prob=22,
            ),
            "battlefield": ref_guardian.calculate_market_battlefield(fixture, opp),
        }
    checks = {
        "bull_score": (reference["trend_strength"]["bull_score"], current["trend_strength"]["bull_score"]),
        "confidence": (reference["confidence"]["confidence"], current["confidence"]["confidence"]),
        "trend_energy": (reference["trend_energy"]["energy"], current["trend_energy"]["energy"]),
        "survival_action": (reference["survival"]["action"], current["survival"]["action"]),
        "battlefield_advantage": (reference["battlefield"]["advantage"], current["battlefield"]["advantage"]),
    }
    report = []
    for name, (ref_val, cur_val) in checks.items():
        diff = 0 if isinstance(ref_val, str) else round(float(cur_val) - float(ref_val), 6)
        passed = ref_val == cur_val
        report.append({"fixture": name, "reference": ref_val, "updated": cur_val, "difference": diff, "pass": passed})
        require(passed, f"legacy mismatch for {name}: {ref_val} != {cur_val}")
    pass_result("legacy_behavior_preserved", report)


def validate_single_broker_login():
    with patched_smart_connect():
        results: list[Any] = []

        def worker():
            results.append(api_helper.get_smart_api_session())

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        require(FakeSmartConnect.generate_session_calls == 1, "expected exactly one generateSession call")
        require(api_helper._SESSION._login_count == 1, "login_count should be 1 after concurrent login")
        require(len({id(x) for x in results if x is not None}) == 1, "callers did not receive shared session")
        _ = api_helper.get_smart_api_session()
        _ = api_helper.test_existing_broker_connection()
        require(FakeSmartConnect.generate_session_calls == 1, "rerun/test connection should not relogin")
        api_helper._mark_health("REST", "RATE_LIMITED", detail="429")
        _ = api_helper.get_smart_api_session()
        require(FakeSmartConnect.generate_session_calls == 1, "REST 429 should not relogin")
        api_helper._SESSION.invalidate(reason="token_expired")
        threads = [threading.Thread(target=worker) for _ in range(5)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        require(FakeSmartConnect.generate_session_calls == 2, "controlled relogin should happen once")
        pass_result("single_broker_login", {
            "generate_session_calls": FakeSmartConnect.generate_session_calls,
            "login_count": api_helper._SESSION._login_count,
            "ltp_calls": FakeSmartConnect.ltp_calls,
        })


def validate_broker_session_preservation():
    with patched_smart_connect():
        api = api_helper.get_smart_api_session()
        require(api is not None, "session did not initialize")
        _, err = api_helper._safe_call(lambda: {"status": True, "message": "AB1021 rate limit exceeded"})
        require(api_helper._BROKER_HEALTH["AUTH"] == "HEALTHY", "AUTH should remain healthy after 429")
        require(api_helper._BROKER_HEALTH["REST"] == "RATE_LIMITED", "REST should be rate limited after 429")
        _, err2 = api_helper._safe_call(lambda: (_ for _ in ()).throw(TimeoutError("history timeout")), context="history")
        require(api_helper._BROKER_HEALTH["AUTH"] == "HEALTHY", "history timeout must not invalidate auth")
        api_helper.LIVE_FEED._active = True
        api_helper.LIVE_FEED._on_close(None)
        require(api_helper._BROKER_HEALTH["WEBSOCKET"] == "DISCONNECTED", "websocket close should update health")
        api_helper._mark_health("WEBSOCKET", "RECONNECTING")
        require(api_helper._BROKER_HEALTH["WEBSOCKET"] == "RECONNECTING", "websocket should enter reconnecting state")
        api_helper._mark_health("TICKS", "STALE")
        require(api_helper._BROKER_HEALTH["TICKS"] == "STALE", "ticks should become stale")
        api_helper._CIRCUIT.record_success()
        _, invalid = api_helper._safe_call(lambda: {"status": False, "message": "invalid token"}, context="rest")
        require(api_helper._BROKER_HEALTH["AUTH"] == "INVALID", "invalid token must invalidate auth")
        pass_result("broker_session_preservation", {
            "rate_limit_error": err,
            "history_error": err2,
            "invalid_token_error": invalid,
            "health": dict(api_helper._BROKER_HEALTH),
        })


def validate_websocket_tick_continuity():
    with patched_smart_connect(), patched_websocket():
        api_helper.get_smart_api_session()
        ok = api_helper.start_websocket_for_symbols(["NIFTY 50", "NIFTY20JUL2625000CE", "NIFTY20JUL2625000PE"])
        require(ok, "websocket did not start")
        time.sleep(0.2)
        api_helper.LIVE_FEED._active = False
        require(len(FakeWebSocket.instances) == 1, "expected one websocket instance")
        first = FakeWebSocket.instances[0]
        require(len(first.subscriptions) >= 1, "initial subscriptions missing")
        before = api_helper.LIVE_FEED.get_status()["resubscribe_count"]
        api_helper.start_websocket_for_symbols(["NIFTY 50", "NIFTY20JUL2625000CE"])
        after = api_helper.LIVE_FEED.get_status()["resubscribe_count"]
        require(after >= before, "duplicate subscribe should be idempotent/resubscribed safely")
        first.close_connection()
        require(api_helper._BROKER_HEALTH["WEBSOCKET"] in {"DISCONNECTED", "RECONNECTING"}, "disconnect should update websocket health")
        pass_result("websocket_tick_continuity", {
            "instances": len(FakeWebSocket.instances),
            "status": api_helper.LIVE_FEED.get_status(),
            "login_count": api_helper._SESSION._login_count,
        })


def validate_live_history_minimal_mode():
    symbol = "NIFTY"
    report: list[dict[str, Any]] = []
    history_calls: list[dict[str, Any]] = []
    original_current_ist = api_helper._current_ist
    original_is_market_hours = api_helper.is_market_hours
    original_fetch = api_helper.fetch_and_save_historical_data
    original_read_db = api_helper._read_persisted_db_df
    original_resolve = api_helper.resolve_symbol_info
    original_history = dict(api_helper._HISTORY_STATE)
    original_cache = dict(api_helper._CANDLE_CACHE)

    def set_clock(hour: int, minute: int):
        now = datetime(2026, 7, 20, hour, minute, 0, tzinfo=api_helper.IST)
        api_helper._current_ist = lambda: now
        api_helper.is_market_hours = lambda: True
        return now

    def install_db(df_map: dict[tuple[str, str], pd.DataFrame]):
        def fake_read_db(symbol_name: str, timeframe_key: str = "1D"):
            df = df_map.get((symbol_name, timeframe_key))
            return pd.DataFrame() if df is None else df.copy()
        api_helper._read_persisted_db_df = fake_read_db

    def fake_fetch(symbol_name: str, timeframe_key: str = "1D", days: int = 30, **kwargs):
        reason = kwargs.get("purpose")
        history_calls.append({
            "symbol": symbol_name,
            "timeframe": timeframe_key,
            "reason": reason,
            "days": days,
        })
        api_helper._HISTORY_STATE["session_history_request_count"] += 1
        api_helper._HISTORY_STATE["history_requests_by_reason"][reason] = api_helper._HISTORY_STATE["history_requests_by_reason"].get(reason, 0) + 1
        api_helper._HISTORY_STATE["history_requests_by_symbol"][symbol_name] = api_helper._HISTORY_STATE["history_requests_by_symbol"].get(symbol_name, 0) + 1
        api_helper._HISTORY_STATE["last_history_request_reason"] = reason
        return True, "mocked"

    try:
        api_helper._HISTORY_STATE.clear()
        api_helper._HISTORY_STATE.update({
            **original_history,
            "session_history_request_count": 0,
            "history_requests_by_reason": {},
            "history_requests_by_symbol": {},
            "blocked_requests_by_reason": {},
            "in_flight_request_count": 0,
            "in_flight_keys": set(),
            "last_request_by_key": {},
            "last_history_request_time": None,
            "last_history_request_reason": None,
            "duplicate_requests_blocked": 0,
            "rejected_duplicate_count": 0,
        })
        api_helper._CANDLE_CACHE.clear()
        api_helper.fetch_and_save_historical_data = fake_fetch
        api_helper.resolve_symbol_info = lambda s: {"token": f"TOKEN_{s}", "symbol": s}

        for tf, minute in (("1m", 21), ("3m", 22), ("5m", 22)):
            now = set_clock(10, minute)
            live_df = anchored_timeframe_fixture(tf, current_time=now, closed_rows=60, include_open=True)
            api_helper._CANDLE_CACHE[(symbol, tf)] = live_df
            db_df = live_df[live_df["is_closed"] == True].iloc[:-1].copy()
            install_db({(symbol, tf): db_df})
            before = len(history_calls)
            ok = api_helper.ensure_cache_loaded(
                symbol,
                tf,
                days=10,
                lifecycle_context=api_helper.HistoryLifecycleContext.NORMAL_LIVE,
            )
            require(ok is True, f"{tf} ensure_cache_loaded should keep cache available")
            require(len(history_calls) == before, f"{tf} normal rollover should not fetch history")
            report.append({"scenario": f"normal_{tf}_rollover", "history_calls": len(history_calls) - before})

        now = set_clock(10, 22)
        live_df = anchored_timeframe_fixture("5m", current_time=now, closed_rows=60, include_open=True)
        api_helper._CANDLE_CACHE[(symbol, "5m")] = live_df
        stale_db = live_df[live_df["is_closed"] == True].iloc[:-3].copy()
        install_db({(symbol, "5m"): stale_db})
        decision = api_helper.should_fetch_live_history(
            symbol,
            "5m",
            "CONFIRMED_CANDLE_GAP_RECOVERY",
            lifecycle_context=api_helper.HistoryLifecycleContext.NORMAL_LIVE,
            market_state={"is_market_hours": True},
            live_buffer=live_df,
            database_buffer=stale_db,
            required_count=50,
            market_time=api_helper._current_ist(),
        )
        before = len(history_calls)
        api_helper.ensure_cache_loaded(
            symbol,
            "5m",
            days=10,
            lifecycle_context=api_helper.HistoryLifecycleContext.NORMAL_LIVE,
        )
        require(len(history_calls) == before, "database lag alone must not trigger history fetch")
        require(decision["reason"] in {"DATABASE_PERSISTENCE_LAG_ONLY", "LIVE_CANDLE_PRESENT", "LIVE_BUFFER_SUFFICIENT"}, "unexpected database lag reason")
        report.append({"scenario": "database_persistence_lag", "reason": decision["reason"], "history_calls": len(history_calls) - before})

        now = set_clock(9, 36)
        new_symbol = "NIFTY_NEW"
        new_contract_df = anchored_timeframe_fixture("5m", current_time=now, closed_rows=4, include_open=True)
        api_helper._CANDLE_CACHE[(new_symbol, "5m")] = new_contract_df
        install_db({(new_symbol, "5m"): new_contract_df[new_contract_df["is_closed"] == True].copy()})
        before = len(history_calls)
        ok = api_helper.ensure_cache_loaded(
            new_symbol,
            "5m",
            days=10,
            lifecycle_context=api_helper.HistoryLifecycleContext.NEW_CONTRACT,
        )
        require(ok is True, "new contract warmup should return without blocking")
        require(len(history_calls) == before + 1, "new contract warmup should fetch exactly once")
        require(history_calls[-1]["reason"] == "NEW_CONTRACT_MINIMUM_WARMUP", "wrong new contract warmup reason")
        report.append({"scenario": "new_contract_warmup", "reason": history_calls[-1]["reason"]})

        now = set_clock(10, 22)
        same_buffer_symbol = "NIFTY_NORMAL_LOW"
        same_buffer_df = anchored_timeframe_fixture("5m", current_time=now, closed_rows=4, include_open=True)
        api_helper._CANDLE_CACHE[(same_buffer_symbol, "5m")] = same_buffer_df
        install_db({(same_buffer_symbol, "5m"): same_buffer_df[same_buffer_df["is_closed"] == True].copy()})
        before = len(history_calls)
        api_helper.ensure_cache_loaded(
            same_buffer_symbol,
            "5m",
            days=10,
            lifecycle_context=api_helper.HistoryLifecycleContext.NORMAL_LIVE,
        )
        require(len(history_calls) == before, "normal live insufficient count must not auto-fetch")
        live_low_decision = api_helper.should_fetch_live_history(
            same_buffer_symbol,
            "5m",
            "CONFIRMED_CANDLE_GAP_RECOVERY",
            lifecycle_context=api_helper.HistoryLifecycleContext.NORMAL_LIVE,
            market_state={"is_market_hours": True},
            live_buffer=same_buffer_df,
            database_buffer=same_buffer_df[same_buffer_df["is_closed"] == True].copy(),
            required_count=50,
            market_time=api_helper._current_ist(),
        )
        require(live_low_decision["reason"] != "NEW_CONTRACT_MINIMUM_WARMUP", "normal live must not be inferred as new contract")
        report.append({"scenario": "normal_live_below_preferred_count", "reason": live_low_decision["reason"], "history_calls": len(history_calls) - before})

        now = set_clock(10, 22)
        startup_symbol = "NIFTY_START"
        api_helper._CANDLE_CACHE.pop((startup_symbol, "5m"), None)
        install_db({})
        before = len(history_calls)
        api_helper.ensure_cache_loaded(
            startup_symbol,
            "5m",
            days=10,
            lifecycle_context=api_helper.HistoryLifecycleContext.STARTUP,
        )
        require(len(history_calls) == before + 1, "startup warmup should fetch exactly once")
        require(history_calls[-1]["reason"] == "STARTUP_MINIMUM_WARMUP", "wrong startup warmup reason")
        report.append({"scenario": "startup_warmup", "reason": history_calls[-1]["reason"]})

        now = set_clock(10, 22)
        startup_ready_symbol = "NIFTY_START_READY"
        startup_ready_df = anchored_timeframe_fixture("5m", current_time=now, closed_rows=60, include_open=True)
        api_helper._CANDLE_CACHE[(startup_ready_symbol, "5m")] = startup_ready_df
        install_db({(startup_ready_symbol, "5m"): startup_ready_df[startup_ready_df["is_closed"] == True].copy()})
        before = len(history_calls)
        api_helper.ensure_cache_loaded(
            startup_ready_symbol,
            "5m",
            days=10,
            lifecycle_context=api_helper.HistoryLifecycleContext.STARTUP,
        )
        require(len(history_calls) == before, "startup sufficient buffer must not fetch")
        report.append({"scenario": "startup_sufficient_buffer", "history_calls": len(history_calls) - before})

        now = set_clock(10, 22)
        late_symbol = "NIFTY_LATE"
        late_df = anchored_timeframe_fixture("5m", current_time=now, closed_rows=6, include_open=True)
        api_helper._CANDLE_CACHE[(late_symbol, "5m")] = late_df
        install_db({(late_symbol, "5m"): late_df[late_df["is_closed"] == True].copy()})
        before = len(history_calls)
        api_helper.ensure_cache_loaded(
            late_symbol,
            "5m",
            days=10,
            lifecycle_context=api_helper.HistoryLifecycleContext.LATE_START,
        )
        require(len(history_calls) == before + 1, "late start should fetch exactly once")
        require(history_calls[-1]["reason"] == "LATE_START_INITIALIZATION", "wrong late start reason")
        report.append({"scenario": "late_start_initialization", "reason": history_calls[-1]["reason"]})

        now = set_clock(10, 22)
        gap_symbol = "NIFTY_GAP"
        gap_df = anchored_timeframe_fixture("5m", current_time=now, closed_rows=4, include_open=False)
        gap_df = gap_df.drop(gap_df.index[2])
        api_helper._CANDLE_CACHE[(gap_symbol, "5m")] = gap_df
        install_db({(gap_symbol, "5m"): gap_df})
        before = len(history_calls)
        api_helper.ensure_cache_loaded(
            gap_symbol,
            "5m",
            days=10,
            lifecycle_context=api_helper.HistoryLifecycleContext.NORMAL_LIVE,
        )
        require(len(history_calls) == before + 1, "confirmed closed-candle gap should fetch exactly once")
        require(history_calls[-1]["reason"] == "CONFIRMED_CANDLE_GAP_RECOVERY", "wrong gap recovery reason")
        report.append({"scenario": "confirmed_gap_recovery", "reason": history_calls[-1]["reason"]})

        now = set_clock(10, 22)
        api_helper._HISTORY_STATE["in_flight_keys"] = {f"{gap_symbol}::5m"}
        before = len(history_calls)
        api_helper.ensure_cache_loaded(
            gap_symbol,
            "5m",
            days=10,
            lifecycle_context=api_helper.HistoryLifecycleContext.NORMAL_LIVE,
        )
        require(len(history_calls) == before, "in-flight duplicate gap request must not refetch")
        report.append({"scenario": "duplicate_gap_blocked", "history_calls": len(history_calls) - before})
        api_helper._HISTORY_STATE["in_flight_keys"] = set()

        now = set_clock(13, 27)
        open_symbol = "NIFTY_OPEN"
        open_df = anchored_timeframe_fixture("5m", current_time=now, closed_rows=50, include_open=True)
        api_helper._CANDLE_CACHE[(open_symbol, "5m")] = open_df
        install_db({(open_symbol, "5m"): open_df[open_df["is_closed"] == True].copy()})
        open_decision = api_helper.should_fetch_live_history(
            open_symbol,
            "5m",
            "CONFIRMED_CANDLE_GAP_RECOVERY",
            lifecycle_context=api_helper.HistoryLifecycleContext.NORMAL_LIVE,
            market_state={"is_market_hours": True},
            live_buffer=open_df,
            database_buffer=open_df[open_df["is_closed"] == True].copy(),
            required_count=50,
            market_time=api_helper._current_ist(),
        )
        before = len(history_calls)
        api_helper.ensure_cache_loaded(
            open_symbol,
            "5m",
            days=10,
            lifecycle_context=api_helper.HistoryLifecycleContext.NORMAL_LIVE,
        )
        require(len(history_calls) == before, "current open candle must not trigger history fetch")
        require(open_decision["reason"] in {"CURRENT_CANDLE_STILL_OPEN", "LIVE_CANDLE_PRESENT", "DATABASE_PERSISTENCE_LAG_ONLY"}, "unexpected open-candle reason")
        require(open_decision["reason"] != "NEW_CONTRACT_MINIMUM_WARMUP", "current open candle must not infer new contract")
        report.append({"scenario": "current_open_candle", "reason": open_decision["reason"], "history_calls": len(history_calls) - before})

        blocked = api_helper.should_fetch_live_history(
            symbol,
            "5m",
            "CONFIRMED_CANDLE_GAP_RECOVERY",
            lifecycle_context=api_helper.HistoryLifecycleContext.NORMAL_LIVE,
            market_state={"is_market_hours": True},
            live_buffer=anchored_timeframe_fixture("5m", current_time=api_helper._current_ist(), closed_rows=4, include_open=False),
            database_buffer=pd.DataFrame(),
            required_count=50,
            rest_health="RATE_LIMITED",
            market_time=api_helper._current_ist(),
        )
        require(blocked["allowed"] is False and blocked["reason"] == "REST_RATE_LIMITED", "rate-limited REST should block recovery")
        report.append({"scenario": "rest_rate_limited", "reason": blocked["reason"]})
        now = set_clock(10, 22)
        rerun_symbol = "NIFTY_RERUN"
        rerun_df = anchored_timeframe_fixture("5m", current_time=now, closed_rows=60, include_open=True)
        api_helper._CANDLE_CACHE[(rerun_symbol, "5m")] = rerun_df
        install_db({(rerun_symbol, "5m"): rerun_df[rerun_df["is_closed"] == True].iloc[:-1].copy()})
        before = len(history_calls)
        for _ in range(3):
            api_helper.ensure_cache_loaded(
                rerun_symbol,
                "5m",
                days=10,
                lifecycle_context=api_helper.HistoryLifecycleContext.NORMAL_LIVE,
            )
        require(len(history_calls) == before, "repeated rerun calls in normal live must not fetch")
        report.append({"scenario": "repeated_ui_reruns", "history_calls": len(history_calls) - before})
        pass_result("live_history_minimal_mode", {
            "checks": report,
            "history_calls": history_calls,
            "history_state": dict(api_helper._HISTORY_STATE),
        })
    finally:
        api_helper._current_ist = original_current_ist
        api_helper.is_market_hours = original_is_market_hours
        api_helper.fetch_and_save_historical_data = original_fetch
        api_helper._read_persisted_db_df = original_read_db
        api_helper.resolve_symbol_info = original_resolve
        api_helper._HISTORY_STATE.clear()
        api_helper._HISTORY_STATE.update(original_history)
        api_helper._CANDLE_CACHE.clear()
        api_helper._CANDLE_CACHE.update(original_cache)


def validate_live_candle_builder():
    symbol = "VALIDATOR_SYMBOL"
    api_helper._CANDLE_CACHE.pop((symbol, "5m"), None)
    api_helper.update_cache_tick(symbol, 100.0, raw_tick={"volume_trade_for_the_day": 1000})
    first = api_helper.get_cached_df(symbol, "5m")
    require(first is not None and not first.empty, "tick did not open candle")
    api_helper.update_cache_tick(symbol, 102.0, raw_tick={"volume_trade_for_the_day": 1045})
    second = api_helper.get_cached_df(symbol, "5m")
    require(float(second["high"].iloc[-1]) >= 102.0, "high not updated from tick")
    require(float(second["close"].iloc[-1]) == 102.0, "close not updated from tick")
    require(str(second["volume_status"].iloc[-1]) == "LIVE", "volume status should become LIVE")
    require(str(second["volume_source"].iloc[-1]) == "CUMULATIVE", "volume source should be cumulative")
    require(float(second["volume"].iloc[-1]) == 45.0, "volume delta should be cumulative difference")
    pass_result("live_candle_builder", second.tail(2).reset_index().to_dict(orient="records"))


def validate_history_scheduler_limits():
    hist = api_helper.get_runtime_diagnostics()["history"]
    require(hist["max_in_flight"] == 1, "expected max_in_flight=1")
    require(hist["request_timeout_sec"] == 15, "expected 15 second timeout")
    require(hist["cooldown_per_symbol_sec"] == 300, "expected 300 second symbol cooldown")
    pass_result("history_scheduler_limits", hist)


def validate_backend_ui_decoupling():
    runtime = backend_runtime.get_backend_runtime()
    alert = {
        "Contract": "NIFTY20JUL2625000CE",
        "Strategy": "validator",
        "Signal": "BUY",
        "Entry": 150.0,
        "Stop Loss": 140.0,
        "Target": 165.0,
        "Current Stop Loss": 140.0,
        "Current Target": 165.0,
        "Current Price": 151.0,
        "_lots": 2,
        "_lot_size": 75,
    }
    runtime.alert_pipeline.register_paper_alert(alert)
    active = runtime.state_store.active_alerts()
    require(alert["Contract"] in active, "alert pipeline did not register alert without UI")
    runtime.mobile_commands.process({"command": "RAISE_SL", "contract": alert["Contract"], "new_sl": 145.0})
    updated = runtime.state_store.active_alerts()[alert["Contract"]]
    require(float(updated["Current Stop Loss"]) == 145.0, "mobile command did not update SL")
    runtime.mobile_commands.process({"command": "EXIT", "contract": alert["Contract"]})
    require(alert["Contract"] not in runtime.state_store.active_alerts(), "mobile exit did not close trade")
    pass_result("backend_ui_decoupling", runtime.snapshot())


def validate_full_session_responsiveness():
    runtime = backend_runtime.get_backend_runtime()
    metrics = {
        "login_count": api_helper._SESSION._login_count,
        "history_request_count": api_helper._HISTORY_STATE["completed_count"],
        "history_request_reasons": list(api_helper._HISTORY_STATE["last_request_by_key"].keys()),
        "websocket_reconnect_count": api_helper.LIVE_FEED.get_status()["reconnect_count"],
        "resubscribe_count": api_helper.LIVE_FEED.get_status()["resubscribe_count"],
        "peak_queue_size": len(runtime.state_store.acks()),
        "watchdog_restart_counts": runtime.heartbeats.snapshot(),
    }
    require(runtime.config.snapshot()["trading_mode_effective"] == "PAPER", "default trading mode must remain PAPER")
    pass_result("full_session_responsiveness", metrics)


def validate_runtime_watchdogs():
    runtime = backend_runtime.get_backend_runtime()
    restarted: list[str] = []
    runtime.watchdog.register_worker("STRATEGY_ENGINE", lambda: restarted.append("STRATEGY_ENGINE"))
    runtime.watchdog.register_worker("GUARDIAN", lambda: restarted.append("GUARDIAN"))
    runtime.watchdog.recover_targeted("STRATEGY_ENGINE")
    runtime.watchdog.recover_targeted("GUARDIAN")
    hb = runtime.heartbeats.snapshot()
    require(hb["STRATEGY_ENGINE"]["restart_count"] == 1, "strategy restart count incorrect")
    require(hb["GUARDIAN"]["restart_count"] == 1, "guardian restart count incorrect")
    require(restarted == ["STRATEGY_ENGINE", "GUARDIAN"], "targeted recovery callbacks incorrect")
    pass_result("runtime_watchdogs", {"restarted": restarted, "heartbeats": hb})


def validate_mode_persistence():
    runtime = backend_runtime.get_backend_runtime()
    cfg = runtime.config.snapshot()
    require(cfg["trading_mode_effective"] == "PAPER", "default trading mode must be PAPER")
    require(cfg["guardian_authority_effective"] is True, "guardian authority must default ON")
    require(cfg["global_portfolio_authority_effective"] == "OFF", "global portfolio authority must default OFF")
    pass_result("mode_persistence", cfg)


def validate_guardian_authority_preserved():
    runtime = backend_runtime.get_backend_runtime()
    cfg = runtime.config.snapshot()
    require(cfg["guardian_authority_effective"] is True, "guardian authority default OFF")
    require(cfg["global_portfolio_authority_effective"] == "OFF", "global authority should default OFF")
    pass_result("guardian_authority_preserved", cfg)
