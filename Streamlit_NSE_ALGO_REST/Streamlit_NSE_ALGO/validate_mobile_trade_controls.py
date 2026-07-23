from __future__ import annotations

import json
from pathlib import Path

from desktop_runtime import SUPPORTED_MOBILE_CONTROLS
from mobile_control_adapter import request_raise_sl, request_trade_exit
from runtime_paths import CONTROL_REQUESTS_PATH


def _assert(name: str, condition: bool, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"{name} failed: {detail}")
    print(f"PASS: {name}")


def _with_control_requests_reset(fn) -> None:
    backup = None
    if CONTROL_REQUESTS_PATH.exists():
        backup = CONTROL_REQUESTS_PATH.read_text(encoding="utf-8")
    CONTROL_REQUESTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONTROL_REQUESTS_PATH.write_text("[]", encoding="utf-8")
    try:
        fn()
    finally:
        if backup is None:
            try:
                CONTROL_REQUESTS_PATH.unlink()
            except FileNotFoundError:
                pass
        else:
            CONTROL_REQUESTS_PATH.write_text(backup, encoding="utf-8")


def test_sidebar_css_guard() -> None:
    dashboard_path = Path(__file__).with_name("dashboard.py")
    text = dashboard_path.read_text(encoding="utf-8", errors="ignore")
    _assert("sidebar header not hidden", 'header[data-testid="stHeader"] { display:none!important; }' not in text)
    _assert("collapsed control selector present", '[data-testid="stSidebarCollapsedControl"]' in text or '[data-testid="collapsedControl"]' in text)
    _assert("collapsed control hidden", "display:none!important;" in text and "pointer-events:none!important;" in text)
    _assert("collapsed control button selector present", 'button[data-testid="stSidebarCollapsedControl"]' in text or 'button[data-testid="collapsedControl"]' in text)
    _assert("collapsed sidebar forced open width", 'section[data-testid="stSidebar"][aria-expanded="false"]' in text and "min-width:21rem!important;" in text)
    _assert("sidebar top padding reduced", 'section[data-testid="stSidebar"] > div:first-child' in text and "padding-top:0.25rem!important;" in text)
    _assert("sidebar reopen button removed", "nse-sidebar-reopen" not in text and "nse-sidebar-overlay-button" not in text)
    _assert("sidebar auto-open script present", "function ensureSidebarOpen()" in text and "toggle.click()" in text)
    _assert("sidebar auto-open observer present", "new MutationObserver(ensureSidebarOpen)" in text)


def test_previous_shutdown_warning_logic() -> None:
    dashboard_text = Path(__file__).with_name("dashboard.py").read_text(encoding="utf-8", errors="ignore")
    runtime_text = Path(__file__).with_name("desktop_runtime.py").read_text(encoding="utf-8", errors="ignore")
    _assert("dashboard uses previous clean shutdown state", 'previous_clean_shutdown' in dashboard_text)
    _assert("runtime records previous clean shutdown state", '"previous_clean_shutdown"' in runtime_text)


def test_trade_controls_supported() -> None:
    _assert("exit trade supported", "EXIT_TRADE" in SUPPORTED_MOBILE_CONTROLS, str(SUPPORTED_MOBILE_CONTROLS))
    _assert("raise sl supported", "RAISE_SL" in SUPPORTED_MOBILE_CONTROLS, str(SUPPORTED_MOBILE_CONTROLS))


def test_mobile_trade_request_dedupe() -> None:
    def _run() -> None:
        first_exit = request_trade_exit(trade_id="T1", alert_id="A1", contract="NIFTYTESTCE")
        second_exit = request_trade_exit(trade_id="T1", alert_id="A1", contract="NIFTYTESTCE")
        _assert("first exit accepted", bool(first_exit.get("accepted")), str(first_exit))
        _assert("duplicate exit blocked", not bool(second_exit.get("accepted")), str(second_exit))
        _assert("duplicate exit stays queued", str(second_exit.get("status", "")).upper() == "QUEUED", str(second_exit))

        first_sl = request_raise_sl(
            trade_id="T2",
            alert_id="A2",
            contract="NIFTYTESTPE",
            old_sl=90.0,
            requested_sl=95.0,
        )
        second_sl = request_raise_sl(
            trade_id="T2",
            alert_id="A2",
            contract="NIFTYTESTPE",
            old_sl=90.0,
            requested_sl=96.0,
        )
        _assert("first sl accepted", bool(first_sl.get("accepted")), str(first_sl))
        _assert("duplicate sl blocked", not bool(second_sl.get("accepted")), str(second_sl))

        requests = json.loads(CONTROL_REQUESTS_PATH.read_text(encoding="utf-8"))
        _assert("queued request count", len(requests) == 2, str(requests))
        _assert("exit payload fields", requests[0]["request_payload"]["reason"] == "MANUAL_MOBILE_EXIT", str(requests[0]))
        _assert("sl payload fields", "requested_sl" in requests[1]["request_payload"], str(requests[1]))

    _with_control_requests_reset(_run)


if __name__ == "__main__":
    test_sidebar_css_guard()
    test_previous_shutdown_warning_logic()
    test_trade_controls_supported()
    test_mobile_trade_request_dedupe()
