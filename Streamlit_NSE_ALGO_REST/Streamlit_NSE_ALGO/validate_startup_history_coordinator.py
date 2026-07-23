from __future__ import annotations

import ast
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import api_helper


ROOT = Path(__file__).resolve().parent
API_HELPER_PATH = ROOT / "api_helper.py"


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


@contextmanager
def _patched_fetch(simulated_fetch):
    original = api_helper.fetch_and_save_historical_data
    try:
        api_helper.fetch_and_save_historical_data = simulated_fetch
        yield
    finally:
        api_helper.fetch_and_save_historical_data = original


def test_source_guardrails() -> None:
    source = API_HELPER_PATH.read_text(encoding="utf-8", errors="ignore")
    _assert("_HISTORY_REQUEST_LOCK" in source, "History fetches should be serialized by a shared lock")
    _assert("category=_HISTORY_REST_CATEGORY" in source, "getCandleData should be tagged as history REST")
    _assert("request_history_warmup(" in source, "A startup history warmup coordinator should exist")
    _assert("PriorityQueue" in source or "_STARTUP_WARMUP_QUEUE" in source, "Warmup requests should share a single queue")


def test_priority_dedupe_and_single_concurrency() -> None:
    active = 0
    max_active = 0
    order = []
    lock = threading.Lock()

    def fake_fetch(symbol_name: str, timeframe_key: str = "5m", days: int = 1, **kwargs):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
            order.append(str(symbol_name))
        time.sleep(0.15)
        with lock:
            active -= 1
        return True, f"ok:{symbol_name}:{timeframe_key}:{days}"

    symbols = [
        ("NIFTY 50", 1),
        ("NIFTY17JUL2624500CE", 2),
        ("NIFTY17JUL2624500PE", 3),
    ]
    with _patched_fetch(fake_fetch):
        for symbol, priority in symbols:
            api_helper.request_history_warmup(symbol, timeframe_key="5m", priority=priority, source="validator")
        duplicate = api_helper.request_history_warmup("NIFTY 50", timeframe_key="5m", priority=1, source="validator")
        _assert(duplicate.get("status") in {"QUEUED", "RUNNING", "READY"}, "Duplicate warmup should reuse the existing request")
        results = [api_helper.wait_for_history_warmup(symbol, "5m", timeout_sec=5.0) for symbol, _ in symbols]

    _assert(all(item.get("status") == "READY" for item in results), "All queued warmups should complete")
    _assert(order[:3] == ["NIFTY 50", "NIFTY17JUL2624500CE", "NIFTY17JUL2624500PE"], "Warmup order should be NIFTY then CE then PE")
    _assert(max_active == 1, "Startup history coordinator must allow only one in-flight warmup")
    _assert(api_helper._STARTUP_WARMUP_MAX_CONCURRENCY == 1, "Coordinator should record max warmup concurrency as one")


def test_shared_cooldown_source_behavior() -> None:
    source = API_HELPER_PATH.read_text(encoding="utf-8", errors="ignore")
    tree = ast.parse(source)
    safe_call_nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_safe_call"]
    _assert(safe_call_nodes, "api_helper.py should define _safe_call")
    safe_call_text = ast.get_source_segment(source, safe_call_nodes[0]) or ""
    _assert("return None, msg or \"Rate limited\"" in safe_call_text, "Rate limits should stop immediately instead of retrying in a loop")
    _assert("return None, last_err" in safe_call_text, "Rate-limited exceptions should stop immediately instead of retrying in a loop")


if __name__ == "__main__":
    test_source_guardrails()
    test_priority_dedupe_and_single_concurrency()
    test_shared_cooldown_source_behavior()
    print("validate_startup_history_coordinator.py: OK")
