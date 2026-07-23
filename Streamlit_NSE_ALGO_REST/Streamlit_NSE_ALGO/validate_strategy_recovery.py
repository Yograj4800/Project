from __future__ import annotations

import time
import threading
import types
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pandas as pd

import api_helper


SYMBOL = "NIFTY 50"
TF = "5m"


def _make_df(latest_ts: str, rows: int = 3) -> pd.DataFrame:
    end = pd.Timestamp(latest_ts)
    if end.tzinfo is None:
        end = end.tz_localize("Asia/Kolkata")
    idx = pd.date_range(end=end, periods=rows, freq="5min")
    return pd.DataFrame(
        {
            "open": [1.0] * rows,
            "high": [1.0] * rows,
            "low": [1.0] * rows,
            "close": [1.0] * rows,
            "volume": [1.0] * rows,
        },
        index=idx,
    )


def _reset_state() -> None:
    key = api_helper._candle_key(SYMBOL, TF)
    with api_helper._CANDLE_SNAPSHOT_LOCK:
        api_helper._CANDLE_SNAPSHOTS.pop(key, None)
    with api_helper._CANDLE_CACHE_LOCK:
        api_helper._CANDLE_CACHE.pop(key, None)
        api_helper._CACHE_LOADED.pop(key, None)
    with api_helper._RECOVERY_STATE_LOCK:
        api_helper._RECOVERY_STATE.pop(key, None)


def _assert(name: str, condition: bool, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"{name} failed: {detail}")
    print(f"PASS: {name}")


def test_expected_boundaries() -> None:
    cases_current = {
        "2026-07-08 09:14:00+05:30": None,
        "2026-07-08 09:15:00+05:30": "2026-07-08 09:15:00+05:30",
        "2026-07-08 09:17:00+05:30": "2026-07-08 09:15:00+05:30",
        "2026-07-08 09:19:59+05:30": "2026-07-08 09:15:00+05:30",
        "2026-07-08 09:20:00+05:30": "2026-07-08 09:20:00+05:30",
        "2026-07-08 09:20:01+05:30": "2026-07-08 09:20:00+05:30",
        "2026-07-08 13:57:00+05:30": "2026-07-08 13:55:00+05:30",
        "2026-07-08 15:29:00+05:30": "2026-07-08 15:25:00+05:30",
        "2026-07-08 15:30:00+05:30": "2026-07-08 15:25:00+05:30",
        "2026-07-08 15:31:00+05:30": "2026-07-08 15:25:00+05:30",
        "2026-07-11 10:00:00+05:30": None,
    }
    for raw_now, expected in cases_current.items():
        actual = api_helper._expected_latest_feed_candle_ts(TF, now_ts=pd.Timestamp(raw_now), feed_mode="CURRENT_BUCKET")
        actual = None if actual is None else str(actual)
        _assert(f"CURRENT_BUCKET {raw_now}", actual == expected, f"{actual} != {expected}")

    cases_completed = {
        "2026-07-08 09:15:00+05:30": None,
        "2026-07-08 09:17:00+05:30": None,
        "2026-07-08 09:20:00+05:30": "2026-07-08 09:15:00+05:30",
        "2026-07-08 13:57:00+05:30": "2026-07-08 13:50:00+05:30",
        "2026-07-08 15:31:00+05:30": "2026-07-08 15:20:00+05:30",
    }
    for raw_now, expected in cases_completed.items():
        actual = api_helper._expected_latest_feed_candle_ts(TF, now_ts=pd.Timestamp(raw_now), feed_mode="COMPLETED_ONLY")
        actual = None if actual is None else str(actual)
        _assert(f"COMPLETED_ONLY {raw_now}", actual == expected, f"{actual} != {expected}")


def test_healthy_no_recovery() -> None:
    _reset_state()
    df = _make_df("2026-07-08 13:55:00+05:30")
    api_helper._publish_candle_snapshot(SYMBOL, TF, df, source="test", status="HEALTHY")
    original_datetime = api_helper.datetime

    class FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            base = cls(2026, 7, 8, 13, 57, 0)
            return base if tz is None else base.astimezone(tz)

    api_helper.datetime = FakeDateTime
    try:
        result = api_helper.read_live_strategy_candles(
            SYMBOL,
            TF,
            reader="test",
        )
        _assert("healthy input status", result["status"] in ("HEALTHY", "DEGRADED_LAG", "MARKET_CLOSED", "PREOPEN_READY", "PREVIOUS_SESSION_COMPLETE"))
        _assert("healthy no recovery inflight", not result["recovery_in_flight"])
    finally:
        api_helper.datetime = original_datetime


def test_async_single_flight_and_fast_return() -> None:
    _reset_state()
    empty_df = pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    api_helper._publish_candle_snapshot(SYMBOL, TF, empty_df, source="test", status="STALE")

    original_fetch = api_helper.fetch_and_save_historical_data
    original_datetime = api_helper.datetime
    calls = {"count": 0}

    class FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            base = cls(2026, 7, 8, 13, 57, 0)
            return base if tz is None else base.astimezone(tz)

    def fake_fetch(symbol_name: str, timeframe_key: str = "5m", days: int = 10, **kwargs):
        calls["count"] += 1
        time.sleep(2.0)
        fresh = _make_df("2026-07-08 13:55:00+05:30")
        api_helper._publish_candle_snapshot(symbol_name, timeframe_key, fresh, source="test_fetch", status="HEALTHY")
        return True, "mock ok"

    api_helper.fetch_and_save_historical_data = fake_fetch
    api_helper.datetime = FakeDateTime
    try:
        started = time.perf_counter()
        first = api_helper.read_live_strategy_candles(SYMBOL, TF, reader="test_async")
        elapsed = time.perf_counter() - started
        _assert("stale read returns fast", elapsed < 1.0, f"elapsed={elapsed:.3f}s")
        _assert("stale recovery queued", first["recovery_status"] in ("RECOVERY_QUEUED", "SYNCING"))
        second = api_helper.read_live_strategy_candles(SYMBOL, TF, reader="test_async")
        _assert("single flight count immediate", calls["count"] <= 1, f"calls={calls['count']}")
        _assert("single flight status", second["recovery_status"] in ("RECOVERY_QUEUED", "SYNCING"))
        time.sleep(2.5)
        final = api_helper.read_live_strategy_candles(SYMBOL, TF, reader="test_async")
        _assert("recovery executed once", calls["count"] == 1, f"calls={calls['count']}")
        _assert("recovery healthy", final["status"] in ("HEALTHY", "DEGRADED_LAG"))
    finally:
        api_helper.fetch_and_save_historical_data = original_fetch
        api_helper.datetime = original_datetime


def test_failed_recovery_cooldown() -> None:
    _reset_state()
    empty_df = pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    api_helper._publish_candle_snapshot(SYMBOL, TF, empty_df, source="test", status="STALE")

    original_fetch = api_helper.fetch_and_save_historical_data
    original_datetime = api_helper.datetime
    calls = {"count": 0}

    class FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            base = cls(2026, 7, 8, 13, 57, 0)
            return base if tz is None else base.astimezone(tz)

    def fake_fail(*args, **kwargs):
        calls["count"] += 1
        return False, "mock fail"

    api_helper.fetch_and_save_historical_data = fake_fail
    api_helper.datetime = FakeDateTime
    try:
        api_helper.read_live_strategy_candles(SYMBOL, TF, reader="test_fail")
        time.sleep(0.5)
        state_after_fail = api_helper._get_recovery_state(api_helper._candle_key(SYMBOL, TF))
        _assert("failed recovery state", state_after_fail["status"] == "FETCH_FAILED", str(state_after_fail))
        api_helper.read_live_strategy_candles(SYMBOL, TF, reader="test_fail")
        _assert("cooldown prevents duplicate retry", calls["count"] == 1, f"calls={calls['count']}")
    finally:
        api_helper.fetch_and_save_historical_data = original_fetch
        api_helper.datetime = original_datetime


def test_same_timestamp_healthy() -> None:
    _reset_state()
    df = _make_df("2026-07-08 13:55:00+05:30")
    api_helper._publish_candle_snapshot(SYMBOL, TF, df, source="test", status="HEALTHY")
    health = api_helper._classify_candle_health(
        pd.Timestamp("2026-07-08 13:55:00+05:30"),
        TF,
        now_ts=pd.Timestamp("2026-07-08 13:57:00+05:30"),
    )
    _assert("same timestamp still healthy", health["input_status"] == "HEALTHY", str(health))


def test_market_phase_states() -> None:
    fresh_open = api_helper._classify_candle_health(
        pd.Timestamp("2026-07-08 13:55:00+05:30"),
        TF,
        now_ts=pd.Timestamp("2026-07-08 13:57:00+05:30"),
    )
    _assert("open fresh healthy", fresh_open["input_status"] == "HEALTHY", str(fresh_open))

    stale_open = api_helper._classify_candle_health(
        pd.Timestamp("2026-07-08 10:40:00+05:30"),
        TF,
        now_ts=pd.Timestamp("2026-07-08 13:57:00+05:30"),
    )
    _assert("open stale", stale_open["input_status"] == "STALE", str(stale_open))

    postclose = api_helper._classify_candle_health(
        pd.Timestamp("2026-07-07 15:25:00+05:30"),
        TF,
        now_ts=pd.Timestamp("2026-07-07 20:00:00+05:30"),
    )
    _assert("postclose valid final candle", postclose["input_status"] == "MARKET_CLOSED", str(postclose))

    preopen = api_helper._classify_candle_health(
        pd.Timestamp("2026-07-07 15:25:00+05:30"),
        TF,
        now_ts=pd.Timestamp("2026-07-08 08:45:00+05:30"),
    )
    _assert("preopen previous session ready", preopen["input_status"] == "PREOPEN_READY", str(preopen))

    weekend = api_helper._classify_candle_health(
        pd.Timestamp("2026-07-10 15:25:00+05:30"),
        TF,
        now_ts=pd.Timestamp("2026-07-11 10:00:00+05:30"),
    )
    _assert("weekend previous session complete", weekend["input_status"] == "PREVIOUS_SESSION_COMPLETE", str(weekend))
    _assert("broker grace explicit", weekend["lag_tolerance_sec"] == api_helper.BROKER_CANDLE_GRACE_SEC)


def test_open_market_bypasses_overnight_cooldown() -> None:
    _reset_state()
    key = api_helper._candle_key(SYMBOL, TF)
    empty_df = pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    api_helper._publish_candle_snapshot(SYMBOL, TF, empty_df, source="test", status="NO_DATA")

    with api_helper._RECOVERY_STATE_LOCK:
        api_helper._RECOVERY_STATE[key] = {
            **api_helper._recovery_default_state(),
            "status": "FETCH_FAILED",
            "in_flight": False,
            "attempt_count": 3,
            "last_requested_at": datetime(2026, 7, 7, 20, 0, 0),
            "next_retry_at": datetime(2026, 7, 8, 9, 20, 0),
        }

    original_datetime = api_helper.datetime
    original_fetch = api_helper.fetch_and_save_historical_data
    calls = {"count": 0}

    class FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            base = cls(2026, 7, 8, 9, 16, 0)
            return base if tz is None else base.astimezone(tz)

    def fake_fetch(symbol_name: str, timeframe_key: str = "5m", days: int = 10, **kwargs):
        calls["count"] += 1
        fresh = _make_df("2026-07-08 09:15:00+05:30")
        api_helper._publish_candle_snapshot(symbol_name, timeframe_key, fresh, source="test_fetch", status="HEALTHY")
        return True, "mock ok"

    api_helper.datetime = FakeDateTime
    api_helper.fetch_and_save_historical_data = fake_fetch
    try:
        result = api_helper.read_live_strategy_candles(SYMBOL, TF, reader="test_reset")
        _assert("open bypass overnight cooldown queued", result["recovery_status"] in ("RECOVERY_QUEUED", "SYNCING"), str(result))
        time.sleep(0.5)
        _assert("open bypass overnight cooldown fetch", calls["count"] == 1, f"calls={calls['count']}")
    finally:
        api_helper.datetime = original_datetime
        api_helper.fetch_and_save_historical_data = original_fetch


def test_desktop_build_source_paths() -> None:
    spec_path = api_helper.os.path.join(api_helper.os.path.dirname(api_helper.__file__), "NSE_AI_Trading_Terminal.spec")
    spec_text = open(spec_path, "r", encoding="utf-8").read()
    _assert("spec no old desktop source tree", "Strategy_Engine_Desktop_App" not in spec_text, "stale Desktop_App path still present")


def test_history_merge_and_regression_guard() -> None:
    existing = _make_df("2026-07-08 09:30:00+05:30", rows=4)
    old_only = _make_df("2026-07-03 09:35:00+05:30", rows=4)
    merged = api_helper._merge_candle_frames(existing, old_only)
    _assert("merge retains freshest latest", str(merged.index[-1]) == str(existing.index[-1]), str(merged.index[-1]))
    coverage = api_helper._classify_history_fetch_coverage(
        old_only,
        TF,
        now_ts=pd.Timestamp("2026-07-08 09:41:00+05:30"),
    )
    _assert("old-only coverage classified", coverage == "OLD_ONLY_COVERAGE", coverage)


def test_tick_generation_separate_from_candle_generation() -> None:
    _reset_state()
    df = _make_df("2026-07-08 13:55:00+05:30")
    snap1 = api_helper._publish_candle_snapshot(SYMBOL, TF, df, source="test", status="HEALTHY")
    df2 = df.copy()
    df2.iloc[-1, df2.columns.get_loc("close")] = 2.0
    snap2 = api_helper._publish_candle_snapshot(SYMBOL, TF, df2, source="ws_tick", status="HEALTHY")
    _assert("candle generation stable within bucket", snap2["candle_generation"] == snap1["candle_generation"], f"{snap1['candle_generation']}->{snap2['candle_generation']}")
    _assert("tick generation advances within bucket", snap2["tick_generation"] > snap1["tick_generation"], f"{snap1['tick_generation']}->{snap2['tick_generation']}")


def test_resolve_live_price_ws_first() -> None:
    original_get_fresh = api_helper.LIVE_FEED.get_fresh_price
    original_get_age = api_helper.LIVE_FEED.get_price_age
    original_get_price = api_helper.LIVE_FEED.get_price
    original_rest = api_helper.get_live_price
    rest_calls = {"count": 0}
    try:
        api_helper.LIVE_FEED.get_fresh_price = lambda symbol, max_age_seconds=10.0: 24250.5 if symbol == SYMBOL else None
        api_helper.LIVE_FEED.get_price_age = lambda symbol: 0.2
        api_helper.LIVE_FEED.get_price = lambda symbol: 24250.5 if symbol == SYMBOL else None

        def fake_rest(symbol_name: str):
            rest_calls["count"] += 1
            return 99999.0

        api_helper.get_live_price = fake_rest
        resolved = api_helper.resolve_live_price(SYMBOL, allow_db_stale=False)
        _assert("resolver ws source", resolved["source"] == "WS", str(resolved))
        _assert("resolver ws no rest", rest_calls["count"] == 0, f"rest_calls={rest_calls['count']}")
    finally:
        api_helper.LIVE_FEED.get_fresh_price = original_get_fresh
        api_helper.LIVE_FEED.get_price_age = original_get_age
        api_helper.LIVE_FEED.get_price = original_get_price
        api_helper.get_live_price = original_rest


def test_resolve_live_price_rest_throttle() -> None:
    original_get_fresh = api_helper.LIVE_FEED.get_fresh_price
    original_get_age = api_helper.LIVE_FEED.get_price_age
    original_get_price = api_helper.LIVE_FEED.get_price
    original_rest = api_helper.get_live_price
    original_market_cache = api_helper.sys.modules.get("market_cache")
    rest_calls = {"count": 0}

    class FakeMarketCache:
        def get(self, key, default=None):
            return default
        def get_alert_price(self, contract):
            return 0.0, "NONE"

    try:
        api_helper.LIVE_FEED.get_fresh_price = lambda symbol, max_age_seconds=10.0: None
        api_helper.LIVE_FEED.get_price_age = lambda symbol: 999.0
        api_helper.LIVE_FEED.get_price = lambda symbol: None

        def fake_rest(symbol_name: str):
            rest_calls["count"] += 1
            return 123.45

        api_helper.get_live_price = fake_rest
        api_helper.sys.modules["market_cache"] = types.SimpleNamespace(get_market_cache=lambda: FakeMarketCache())
        api_helper._LIVE_PRICE_REST_STATE.clear()
        first = api_helper.resolve_live_price("NIFTY14JUL2624200PE", allow_db_stale=False, rest_min_interval_sec=30.0)
        second = api_helper.resolve_live_price("NIFTY14JUL2624200PE", allow_db_stale=False, rest_min_interval_sec=30.0)
        _assert("rest throttle first source", first["source"] == "REST", str(first))
        _assert("rest throttle second throttled", second["rest_throttled"] is True, str(second))
        _assert("rest throttle count", rest_calls["count"] == 1, f"rest_calls={rest_calls['count']}")
    finally:
        api_helper.LIVE_FEED.get_fresh_price = original_get_fresh
        api_helper.LIVE_FEED.get_price_age = original_get_age
        api_helper.LIVE_FEED.get_price = original_get_price
        api_helper.get_live_price = original_rest
        if original_market_cache is None:
            api_helper.sys.modules.pop("market_cache", None)
        else:
            api_helper.sys.modules["market_cache"] = original_market_cache


def test_ws_close_signature() -> None:
    api_helper.LIVE_FEED._active = True
    api_helper.LIVE_FEED._connected = True
    api_helper.LIVE_FEED._pending_tokens = [{"exchangeType": 1, "tokens": ["26000"]}]
    api_helper.LIVE_FEED._on_close(None, 1006, "socket reset")
    _assert("ws close keeps manager active for retry loop", api_helper.LIVE_FEED._active is True, str(api_helper.LIVE_FEED._active))
    _assert("ws close marks disconnected", api_helper.LIVE_FEED._connected is False, str(api_helper.LIVE_FEED._connected))


def test_recovery_status_clears_to_broker_lag() -> None:
    key = api_helper._candle_key(SYMBOL, TF)
    with api_helper._RECOVERY_STATE_LOCK:
        api_helper._RECOVERY_STATE[key] = {
            **api_helper._recovery_default_state(),
            "status": "CACHE_PUBLICATION_FAILED",
            "in_flight": False,
            "completed_at": datetime.now() - timedelta(seconds=60),
        }
    degraded = {
        "market_phase": "OPEN",
        "input_status": "DEGRADED_LAG",
    }
    healthy = {
        "market_phase": "OPEN",
        "input_status": "HEALTHY",
    }
    degraded_status = api_helper._public_recovery_status(api_helper._get_recovery_state(key), degraded)
    healthy_status = api_helper._public_recovery_status(api_helper._get_recovery_state(key), healthy)
    _assert("degraded lag mapped to broker lag", degraded_status == "BROKER_CANDLE_LAG", degraded_status)
    _assert("healthy clears old failure", healthy_status == "IDLE", healthy_status)


def test_open_alerts_single_owner_source_audit() -> None:
    from pathlib import Path
    dashboard_path = Path(__file__).with_name("dashboard.py")
    text = dashboard_path.read_text(encoding="utf-8", errors="replace")
    _assert("single render callsite", text.count("_render_open_alerts()") == 2, "expected def + one callsite")
    _assert(
        "single active-alert heading render",
        text.count('st.markdown("### 🚨 Active Live Alerts — Trade Protection Engine")') == 1,
        "expected exactly one active-alert heading render call",
    )
    _assert("open alerts not fragment-owned", "@st.fragment(run_every=2)\ndef _render_open_alerts" not in text, "fragment decorator still present")


def test_concurrent_single_flight_race() -> None:
    _reset_state()
    empty_df = pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    api_helper._publish_candle_snapshot(SYMBOL, TF, empty_df, source="test", status="STALE")

    original_fetch = api_helper.fetch_and_save_historical_data
    original_get_executor = api_helper._get_recovery_executor
    original_datetime = api_helper.datetime
    fetch_calls = {"count": 0}
    submit_calls = {"count": 0}
    fetch_lock = threading.Lock()
    submit_lock = threading.Lock()
    caller_count = 8
    barrier = threading.Barrier(caller_count)
    real_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="test_recovery")

    class CountingExecutor:
        def submit(self, fn, *args, **kwargs):
            with submit_lock:
                submit_calls["count"] += 1
            return real_executor.submit(fn, *args, **kwargs)

    class FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            base = cls(2026, 7, 8, 13, 57, 0)
            return base if tz is None else base.astimezone(tz)

    def fake_fetch(symbol_name: str, timeframe_key: str = "5m", days: int = 10, **kwargs):
        with fetch_lock:
            fetch_calls["count"] += 1
        time.sleep(2.0)
        fresh = _make_df("2026-07-08 13:55:00+05:30")
        api_helper._publish_candle_snapshot(symbol_name, timeframe_key, fresh, source="test_fetch", status="HEALTHY")
        return True, "mock ok"

    def worker():
        barrier.wait(timeout=5)
        started = time.perf_counter()
        result = api_helper.read_live_strategy_candles(SYMBOL, TF, reader="test_race")
        elapsed = time.perf_counter() - started
        return elapsed, result

    api_helper.fetch_and_save_historical_data = fake_fetch
    api_helper._get_recovery_executor = lambda: CountingExecutor()
    api_helper.datetime = FakeDateTime
    try:
        with ThreadPoolExecutor(max_workers=caller_count) as callers:
            results = [f.result(timeout=5) for f in [callers.submit(worker) for _ in range(caller_count)]]
        for idx, (elapsed, result) in enumerate(results, start=1):
            _assert(f"concurrent caller {idx} fast return", elapsed < 1.0, f"elapsed={elapsed:.3f}s")
            _assert(
                f"concurrent caller {idx} recovery state",
                result["recovery_status"] in ("RECOVERY_QUEUED", "SYNCING"),
                str(result["recovery_status"]),
            )
        _assert("concurrent submit count", submit_calls["count"] == 1, f"submits={submit_calls['count']}")
        _assert("concurrent fetch count", fetch_calls["count"] == 1, f"fetches={fetch_calls['count']}")
        time.sleep(2.5)
        final = api_helper.read_live_strategy_candles(SYMBOL, TF, reader="test_race")
        _assert("concurrent recovery healthy", final["status"] in ("HEALTHY", "DEGRADED_LAG"))
    finally:
        api_helper.fetch_and_save_historical_data = original_fetch
        api_helper._get_recovery_executor = original_get_executor
        api_helper.datetime = original_datetime
        real_executor.shutdown(wait=True)


if __name__ == "__main__":
    started = datetime.now()
    test_expected_boundaries()
    test_healthy_no_recovery()
    test_history_merge_and_regression_guard()
    test_tick_generation_separate_from_candle_generation()
    test_resolve_live_price_ws_first()
    test_resolve_live_price_rest_throttle()
    test_ws_close_signature()
    test_recovery_status_clears_to_broker_lag()
    test_async_single_flight_and_fast_return()
    test_failed_recovery_cooldown()
    test_same_timestamp_healthy()
    test_market_phase_states()
    test_open_market_bypasses_overnight_cooldown()
    test_desktop_build_source_paths()
    test_open_alerts_single_owner_source_audit()
    test_concurrent_single_flight_race()
    print(f"All validation checks passed in {(datetime.now() - started).total_seconds():.2f}s")
