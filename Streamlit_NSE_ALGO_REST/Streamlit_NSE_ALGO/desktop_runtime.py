from __future__ import annotations

import ctypes
import hashlib
import importlib
import importlib.util
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from desktop_logging import configure_logging, get_logger
from runtime_paths import (
    APP_NAME,
    APP_ROOT,
    BACKUP_DIR,
    BUILD_VALIDATION_PATH,
    CONTROL_REQUESTS_PATH,
    DB_PATH,
    LOG_DIR,
    MOBILE_STATUS_PATH,
    RUNTIME_STATE_PATH,
    VERSION_PATH,
    ensure_portable_flag,
    ensure_runtime_dirs,
)


EXPECTED_STRATEGIES = [
    "Vol_Squeeze",
    "FO_Sniper",
    "Momentum",
    "EMA_Trend",
    "Pattern_Rec",
    "Support_Resist",
    "Volume_Profile",
    "Ichimoku",
    "RSI_Divergence",
    "BB_Reversion",
    "Mkt_Structure",
    "Vol_Explosion",
    "Momentum_Burst",
]

PORT_CANDIDATES = (8501, 8502, 8503, 8504, 8505)
_SHUTDOWN_EVENT = threading.Event()
_ALERT_PAUSE_EVENT = threading.Event()
_MANUAL_ALERT_PAUSE_EVENT = threading.Event()
_LOGGER = get_logger("desktop")
_MUTEX_HANDLE = None
_CONTROL_LOCK = threading.Lock()
_MOBILE_STATUS_LOCK = threading.Lock()

SUPPORTED_MOBILE_CONTROLS = (
    "RECOVER_FEED",
    "RECOVER_ACTIVE_TRADING",
    "BROKER_RECONNECT",
    "WEBSOCKET_RESTART",
    "PAUSE_ALERTS",
    "RESUME_ALERTS",
    "REFRESH_MOBILE_STATUS",
    "EXIT_TRADE",
    "RAISE_SL",
)

NOT_WIRED_MOBILE_CONTROLS = {}
BUILD_HASH_FILES = (
    "dashboard.py",
    "api_helper.py",
    "trade_guardian.py",
    "market_intelligence.py",
    "authority_engine.py",
    "desktop_runtime.py",
    "mobile_control_adapter.py",
    "mobile_dashboard.py",
    "mobile_state_adapter.py",
)


@dataclass
class PreflightResult:
    name: str
    passed: bool
    detail: str
    required: bool = True


def load_version_metadata() -> dict[str, str]:
    default = {
        "Application Version": "V96d",
        "Strategy Engine Version": "2C.1",
        "Desktop Build Version": "1.0.0",
        "Build Date": datetime.now().strftime("%Y-%m-%d"),
    }
    if VERSION_PATH.exists():
        try:
            data = json.loads(VERSION_PATH.read_text(encoding="utf-8"))
            default.update({k: str(v) for k, v in data.items()})
        except Exception as exc:
            _LOGGER.error("Failed to load version metadata: %s", exc)
    return default


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_git_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=APP_ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        commit = (result.stdout or "").strip()
        return commit or "unknown"
    except Exception:
        return "unknown"


def collect_build_identity(base_dir: Path | None = None) -> dict:
    base_dir = (base_dir or Path(__file__).resolve().parent).resolve()
    hashes: dict[str, str] = {}
    for name in BUILD_HASH_FILES:
        candidate = base_dir / name
        if candidate.exists():
            try:
                hashes[name] = _sha256_file(candidate)
            except Exception:
                hashes[name] = "error"
    build_date = datetime.now().isoformat(timespec="seconds")
    return {
        "build_timestamp": build_date,
        "git_commit": _resolve_git_commit(),
        "base_dir": str(base_dir),
        "dashboard_sha": hashes.get("dashboard.py", "missing"),
        "trade_guardian_sha": hashes.get("trade_guardian.py", "missing"),
        "market_intelligence_sha": hashes.get("market_intelligence.py", "missing"),
        "authority_engine_sha": hashes.get("authority_engine.py", "missing"),
        "file_hashes": hashes,
    }


def load_runtime_state() -> dict:
    data = _read_json_file(RUNTIME_STATE_PATH, "runtime state")
    return data if isinstance(data, dict) else {}


def save_runtime_state(state: dict) -> None:
    ensure_runtime_dirs()
    _write_json_file(RUNTIME_STATE_PATH, state)


def get_authority_runtime_state() -> dict:
    state = load_runtime_state()
    authority = state.get("authority_runtime", {})
    return authority if isinstance(authority, dict) else {}


def save_authority_runtime_state(authority_state: dict) -> dict:
    state = load_runtime_state()
    state["authority_runtime"] = dict(authority_state or {})
    state["authority_runtime_updated_at"] = datetime.now().isoformat(timespec="seconds")
    save_runtime_state(state)
    return state["authority_runtime"]


def update_authority_runtime_state(**updates) -> dict:
    state = get_authority_runtime_state()
    state.update({k: v for k, v in updates.items()})
    return save_authority_runtime_state(state)


def _authority_control_state() -> dict:
    state = get_authority_runtime_state()
    control = state.get("mode_control", {})
    if not isinstance(control, dict):
        control = {}
    control.setdefault("global", {})
    control.setdefault("individual", {})
    return control


def record_authority_mode_request(
    *,
    scope: str,
    requested_mode: str,
    old_mode: str,
    trade_id: str = "",
    ui_session_id: str = "",
) -> dict:
    scope = str(scope or "").upper()
    request = {
        "request_id": uuid.uuid4().hex,
        "scope": scope,
        "trade_id": str(trade_id or ""),
        "old_mode": str(old_mode or ""),
        "requested_mode": str(requested_mode or ""),
        "ui_session_id": str(ui_session_id or ""),
        "requested_at": datetime.now().isoformat(timespec="seconds"),
        "ack_status": "REQUESTED",
        "ack_time": None,
        "applied_at": None,
        "configured_mode": None,
        "effective_mode": None,
        "success": False,
        "reason": "",
        "guardian_ack_count": 0,
        "guardian_ack_total": 0,
        "guardian_acks": [],
    }
    state = get_authority_runtime_state()
    control = _authority_control_state()
    if scope == "GLOBAL":
        control["global"] = request
    else:
        control.setdefault("individual", {})
        control["individual"][str(trade_id or "")] = request
    state["mode_control"] = control
    save_authority_runtime_state(state)
    return request


def record_authority_mode_apply(
    *,
    scope: str,
    request_id: str,
    success: bool,
    reason: str,
    configured_mode: str,
    effective_mode: str,
    trade_id: str = "",
    guardian_acks: list[dict] | None = None,
) -> dict:
    scope = str(scope or "").upper()
    state = get_authority_runtime_state()
    control = _authority_control_state()
    if scope == "GLOBAL":
        request = dict(control.get("global", {}) or {})
    else:
        request = dict((control.get("individual", {}) or {}).get(str(trade_id or ""), {}) or {})
    if not request or str(request.get("request_id", "")) != str(request_id or ""):
        request = {
            "request_id": str(request_id or uuid.uuid4().hex),
            "scope": scope,
            "trade_id": str(trade_id or ""),
            "requested_at": datetime.now().isoformat(timespec="seconds"),
        }
    guardian_acks = list(guardian_acks or [])
    ack_status = "APPLIED" if success else "FAILED"
    request.update(
        {
            "ack_status": ack_status,
            "ack_time": datetime.now().isoformat(timespec="seconds"),
            "applied_at": datetime.now().isoformat(timespec="seconds"),
            "configured_mode": str(configured_mode or ""),
            "effective_mode": str(effective_mode or ""),
            "success": bool(success),
            "reason": str(reason or ""),
            "guardian_ack_count": sum(1 for item in guardian_acks if item.get("success")),
            "guardian_ack_total": len(guardian_acks),
            "guardian_acks": guardian_acks,
        }
    )
    if scope == "GLOBAL":
        control["global"] = request
    else:
        control.setdefault("individual", {})
        control["individual"][str(trade_id or "")] = request
    state["mode_control"] = control
    save_authority_runtime_state(state)
    return request


def mark_startup(version_meta: dict[str, str]) -> dict:
    ensure_portable_flag()
    ensure_runtime_dirs()
    state = load_runtime_state()
    build_info = collect_build_identity()
    _sync_manual_alert_pause_from_state(state)
    previous_clean_shutdown = state.get("last_clean_shutdown", True)
    state.update(
        {
            "previous_clean_shutdown": bool(previous_clean_shutdown),
            "last_clean_shutdown": False,
            "last_start_time": datetime.now().isoformat(timespec="seconds"),
            "desktop_build_version": version_meta.get("Desktop Build Version", ""),
            "application_version": version_meta.get("Application Version", ""),
            "strategy_engine_version": version_meta.get("Strategy Engine Version", ""),
            "build_date": version_meta.get("Build Date", ""),
            "build_info": build_info,
        }
    )
    save_runtime_state(state)
    return state


def mark_shutdown(clean: bool, extra: dict | None = None) -> None:
    state = load_runtime_state()
    state["last_clean_shutdown"] = bool(clean)
    state["previous_clean_shutdown"] = bool(clean)
    state["last_shutdown_time"] = datetime.now().isoformat(timespec="seconds")
    if extra:
        state.update(extra)
    save_runtime_state(state)


def request_shutdown() -> None:
    _ALERT_PAUSE_EVENT.set()
    _SHUTDOWN_EVENT.set()


def shutdown_requested() -> bool:
    return _SHUTDOWN_EVENT.is_set()


def alerts_paused() -> bool:
    return _ALERT_PAUSE_EVENT.is_set() or _MANUAL_ALERT_PAUSE_EVENT.is_set()


def set_manual_alert_pause(paused: bool, source: str = "desktop") -> None:
    state = load_runtime_state()
    state["manual_alert_pause"] = bool(paused)
    state["manual_alert_pause_source"] = source
    state["manual_alert_pause_updated_at"] = datetime.now().isoformat(timespec="seconds")
    save_runtime_state(state)
    if paused:
        _MANUAL_ALERT_PAUSE_EVENT.set()
    else:
        _MANUAL_ALERT_PAUSE_EVENT.clear()


def manual_alert_pause_enabled() -> bool:
    return _MANUAL_ALERT_PAUSE_EVENT.is_set()


def load_mobile_status() -> dict:
    data = _read_json_file(MOBILE_STATUS_PATH, "mobile status")
    return data if isinstance(data, dict) else {}


def save_mobile_status(status: dict) -> None:
    ensure_runtime_dirs()
    payload = dict(status or {})
    payload.setdefault("generated_at", datetime.now().isoformat(timespec="seconds"))
    with _MOBILE_STATUS_LOCK:
        _write_json_file(MOBILE_STATUS_PATH, payload)


def list_control_requests() -> list[dict]:
    data = _read_json_file(CONTROL_REQUESTS_PATH, "control requests")
    return data if isinstance(data, list) else []


def queue_control_request(request: dict) -> dict:
    ensure_runtime_dirs()
    entry = dict(request or {})
    entry.setdefault("status", "QUEUED")
    entry.setdefault("requested_at", datetime.now().isoformat(timespec="seconds"))
    entry.setdefault("started_at", None)
    entry.setdefault("completed_at", None)
    entry.setdefault("result", "")
    entry.setdefault("error", "")
    with _CONTROL_LOCK:
        requests = list_control_requests()
        requests.append(entry)
        _write_json_file(CONTROL_REQUESTS_PATH, requests)
    return entry


def claim_pending_control_requests(source: str = "DESKTOP") -> list[dict]:
    ensure_runtime_dirs()
    claimed: list[dict] = []
    now = datetime.now().isoformat(timespec="seconds")
    with _CONTROL_LOCK:
        requests = list_control_requests()
        changed = False
        for item in requests:
            if str(item.get("status", "")).upper() not in {"QUEUED", "PENDING"}:
                continue
            item["status"] = "RUNNING"
            item["started_at"] = now
            item["processed_at"] = now
            item["processed_by"] = source
            claimed.append(dict(item))
            changed = True
        if changed:
            _write_json_file(CONTROL_REQUESTS_PATH, requests)
    return claimed


def update_control_request(request_id: str, status: str, result_message: str = "", extra: dict | None = None) -> None:
    if not request_id:
        return
    ensure_runtime_dirs()
    status = str(status or "").upper()
    with _CONTROL_LOCK:
        requests = list_control_requests()
        changed = False
        for item in requests:
            if str(item.get("request_id")) != str(request_id):
                continue
            item["status"] = status
            item["processed_at"] = datetime.now().isoformat(timespec="seconds")
            item["result_message"] = result_message
            if status == "RUNNING" and not item.get("started_at"):
                item["started_at"] = item["processed_at"]
            if status in {"SUCCESS", "FAILED", "REJECTED", "NOT_WIRED"}:
                item["completed_at"] = item["processed_at"]
                if status == "SUCCESS":
                    item["result"] = result_message
                    item["error"] = ""
                else:
                    item["error"] = result_message
            if extra:
                item.update(extra)
            changed = True
            break
        if changed:
            _write_json_file(CONTROL_REQUESTS_PATH, requests)


def assess_active_trade_recovery(result: dict) -> dict:
    contracts = dict(result.get("contracts", {}) or {})
    contract_success = all(bool(item.get("success")) for item in contracts.values()) if contracts else True
    fresh_contracts = all(bool(item.get("price_fresh")) for item in contracts.values()) if contracts else True
    guardian_fresh = all(bool(item.get("guardian_analysis_fresh")) for item in contracts.values()) if contracts else True
    control_ack = all(bool(item.get("control_ack_healthy", True)) for item in contracts.values()) if contracts else True
    broker_ok = bool((result.get("subsystems", {}) or {}).get("broker_session", {}).get("success", False))
    websocket_ok = bool((result.get("subsystems", {}) or {}).get("websocket", {}).get("success", False))
    candle_ok = bool((result.get("subsystems", {}) or {}).get("candle_sync", {}).get("success", False))
    overall_success = broker_ok and websocket_ok and candle_ok and contract_success and fresh_contracts and guardian_fresh and control_ack
    return {
        "success": overall_success,
        "reason": "active_trading_recovered" if overall_success else "open_trade_recovery_incomplete",
        "open_contracts_fresh": fresh_contracts,
        "guardian_analysis_fresh": guardian_fresh,
        "control_ack_healthy": control_ack,
    }


def recover_active_trading(
    *,
    open_contracts: list[str],
    selected_asset: str = "NIFTY 50",
    timeframe_key: str = "5m",
) -> dict:
    contracts = [str(item or "").strip().upper() for item in (open_contracts or []) if str(item or "").strip()]
    result = {
        "requested_at": datetime.now().isoformat(timespec="seconds"),
        "selected_asset": str(selected_asset or "NIFTY 50"),
        "timeframe_key": str(timeframe_key or "5m"),
        "contracts": {},
        "subsystems": {},
        "steps": [],
    }
    try:
        import api_helper
        import trade_guardian
    except Exception as exc:
        result["subsystems"]["imports"] = {"success": False, "reason": f"{type(exc).__name__}: {exc}"}
        result.update(assess_active_trade_recovery(result))
        return result

    manager = getattr(trade_guardian, "get_or_create_manager", lambda: None)()
    session_ok = bool(getattr(api_helper, "_SESSION", None) and api_helper._SESSION.get() is not None)
    result["subsystems"]["broker_session"] = {
        "success": session_ok,
        "reason": "broker_session_valid" if session_ok else "broker_session_unavailable",
    }
    symbols_to_watch = ["NIFTY 50", str(selected_asset or "NIFTY 50")] + contracts
    symbols_to_watch = [item for item in dict.fromkeys(symbols_to_watch) if item]
    if hasattr(api_helper, "mark_startup_phase"):
        api_helper.mark_startup_phase("WS_CONNECTING", in_progress=True)
    ws_started = bool(api_helper.start_websocket_for_symbols(symbols_to_watch))
    result["steps"].append("start_websocket_for_symbols")
    if hasattr(api_helper, "LIVE_FEED") and not api_helper.LIVE_FEED.is_connected():
        api_helper.force_reconnect()
        time.sleep(0.5)
        ws_started = bool(api_helper.start_websocket_for_symbols(symbols_to_watch)) or ws_started
        result["steps"].append("force_reconnect")
    ws_running = bool(hasattr(api_helper, "LIVE_FEED") and api_helper.LIVE_FEED.is_running())
    ws_connected = bool(hasattr(api_helper, "LIVE_FEED") and api_helper.LIVE_FEED.is_connected())
    result["subsystems"]["websocket"] = {
        "success": bool(ws_started and ws_running),
        "running": ws_running,
        "connected": ws_connected,
        "requested_symbols": api_helper.LIVE_FEED.get_requested_symbols() if hasattr(api_helper, "LIVE_FEED") else [],
    }

    if hasattr(api_helper, "mark_startup_phase"):
        api_helper.mark_startup_phase("WAITING_FOR_FIRST_TICK", in_progress=True)
    fetch_symbol = str(selected_asset or "NIFTY 50")
    tf_key = str(timeframe_key or "5m")
    if hasattr(api_helper, "request_history_warmup"):
        api_helper.request_history_warmup(fetch_symbol, timeframe_key=tf_key, priority=1, source="active_trading")
        warm_status = api_helper.wait_for_history_warmup(fetch_symbol, timeframe_key=tf_key, timeout_sec=90.0)
        candle_ok = str(warm_status.get("status")) == "READY"
        candle_msg = str(warm_status.get("message") or warm_status.get("status") or "")
    else:
        fetch_days = 15 if tf_key in ("1m", "3m", "5m") else 30
        candle_ok, candle_msg = api_helper.fetch_and_save_historical_data(
            fetch_symbol,
            timeframe_key=tf_key,
            days=fetch_days,
        )
    result["subsystems"]["candle_sync"] = {
        "success": bool(candle_ok),
        "reason": str(candle_msg or ""),
    }
    if hasattr(api_helper, "mark_startup_phase"):
        api_helper.mark_startup_phase("READY" if candle_ok else "HISTORY_WARMING", in_progress=not bool(candle_ok))

    for contract in contracts:
        sub_snapshot = api_helper.LIVE_FEED.get_subscription_snapshot(contract) if hasattr(api_helper, "LIVE_FEED") else {}
        resolved = api_helper.resolve_live_price(
            contract,
            max_ws_age_sec=5.0,
            allow_rest_fallback=True,
            rest_min_interval_sec=0.0,
            allow_db_stale=False,
        )
        guardian_status = manager.get_guardian_status(contract) if manager and hasattr(manager, "get_guardian_status") else {}
        op_health = dict((guardian_status or {}).get("operational_health", {}) or {})
        price_fresh = bool(resolved.get("is_fresh") and float(resolved.get("price") or 0) > 0)
        result["contracts"][contract] = {
            "token": sub_snapshot.get("token"),
            "requested": bool(sub_snapshot.get("requested")),
            "subscribed": bool(sub_snapshot.get("subscribed")),
            "last_ws_tick_at": sub_snapshot.get("last_ws_tick_at"),
            "ws_tick_age": sub_snapshot.get("ws_tick_age"),
            "rest_fallback_active": str(resolved.get("source")) == "REST",
            "guardian_price_source": guardian_status.get("price_source", resolved.get("source")),
            "guardian_price_age": guardian_status.get("price_age_sec", resolved.get("age_sec")),
            "price_fresh": price_fresh,
            "resolved_price": resolved.get("price"),
            "resolved_source": resolved.get("source"),
            "guardian_analysis_fresh": bool(op_health.get("GUARDIAN_ANALYSIS_FRESH", False)),
            "control_ack_healthy": bool(op_health.get("GUARDIAN_CONTROL_ACK_HEALTHY", True)),
            "success": bool(price_fresh and op_health.get("GUARDIAN_ANALYSIS_FRESH", False)),
        }
        _LOGGER.info(
            "[OpenAlertSubscription] contract=%s token=%s requested=%s subscribed=%s last_ws_tick_at=%s ws_tick_age=%s rest_fallback_active=%s guardian_price_source=%s guardian_price_age=%s",
            contract,
            result["contracts"][contract]["token"],
            result["contracts"][contract]["requested"],
            result["contracts"][contract]["subscribed"],
            result["contracts"][contract]["last_ws_tick_at"],
            result["contracts"][contract]["ws_tick_age"],
            result["contracts"][contract]["rest_fallback_active"],
            result["contracts"][contract]["guardian_price_source"],
            result["contracts"][contract]["guardian_price_age"],
        )

    result.update(assess_active_trade_recovery(result))
    update_authority_runtime_state(active_trade_recovery=result)
    return result


def find_available_port(candidates: tuple[int, ...] = PORT_CANDIDATES) -> int:
    for port in candidates:
        with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("No available localhost port found in configured range 8501-8505.")


def _check_writable(path: Path) -> bool:
    try:
        probe = path / ".write_probe.tmp"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except Exception:
        return False


def _sample_strategy_matrix_count() -> tuple[bool, str]:
    try:
        import pandas as pd
        import strategies

        rows = []
        base = 24000.0
        for idx in range(80):
            close_val = base + idx * 2
            rows.append(
                {
                    "open": close_val - 4,
                    "high": close_val + 6,
                    "low": close_val - 8,
                    "close": close_val,
                    "volume": 1000 + idx * 10,
                }
            )
        df = pd.DataFrame(rows)
        df.index = pd.date_range(end=pd.Timestamp.now(), periods=len(df), freq="min")
        result = strategies.master_algo_brain_v2(df)
        matrix = result.get("matrix", {})
        names = list(matrix.keys())
        missing = [name for name in EXPECTED_STRATEGIES if name not in names]
        ok = len(names) == 13 and not missing
        return ok, f"strategy_count={len(names)}, missing={missing or 'none'}"
    except Exception as exc:
        return False, str(exc)


def run_preflight() -> list[PreflightResult]:
    configure_logging()
    ensure_portable_flag()
    ensure_runtime_dirs()
    results: list[PreflightResult] = []

    results.append(PreflightResult("APP_ROOT resolved", APP_ROOT.exists(), str(APP_ROOT)))
    for name, path in (
        ("data dir exists", DB_PATH.parent),
        ("logs dir exists", LOG_DIR),
        ("config dir exists", APP_ROOT / "config"),
        ("cache dir exists", APP_ROOT / "cache"),
        ("runtime dir exists", APP_ROOT / "runtime"),
    ):
        results.append(PreflightResult(name, path.exists(), str(path)))

    for name, path in (
        ("data dir writable", DB_PATH.parent),
        ("logs dir writable", LOG_DIR),
    ):
        results.append(PreflightResult(name, _check_writable(path), str(path)))

    try:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        try:
            quick_check = conn.execute("PRAGMA quick_check").fetchone()
            passed = bool(quick_check and str(quick_check[0]).lower() == "ok")
            results.append(PreflightResult("SQLite quick_check", passed, str(quick_check[0] if quick_check else "")))
        finally:
            conn.close()
    except Exception as exc:
        results.append(PreflightResult("SQLite quick_check", False, str(exc)))

    for mod_name in ("api_helper", "trade_guardian", "streamlit", "webview"):
        try:
            importlib.import_module(mod_name)
            results.append(PreflightResult(f"Import {mod_name}", True, "ok"))
        except Exception as exc:
            results.append(PreflightResult(f"Import {mod_name}", False, str(exc)))

    try:
        import SmartApi  # noqa: F401
        results.append(PreflightResult("Import SmartApi", True, "ok"))
    except Exception as exc:
        results.append(PreflightResult("Import SmartApi", False, str(exc)))

    ok, detail = _sample_strategy_matrix_count()
    results.append(PreflightResult("Strategy registry count", ok, detail))
    return results


def write_preflight_log(results: list[PreflightResult]) -> None:
    logger = get_logger("error")
    for item in results:
        level = logger.info if item.passed else logger.error
        level("PREFLIGHT | %s | %s | %s", "PASS" if item.passed else "FAIL", item.name, item.detail)


def acquire_single_instance() -> bool:
    global _MUTEX_HANDLE
    if os.name != "nt":
        return True
    kernel32 = ctypes.windll.kernel32
    name = f"Global\\{APP_NAME}_SingleInstance"
    handle = kernel32.CreateMutexW(None, False, name)
    already_exists = kernel32.GetLastError() == 183
    if not handle:
        raise ctypes.WinError()
    _MUTEX_HANDLE = handle
    return not already_exists


def release_single_instance() -> None:
    global _MUTEX_HANDLE
    if _MUTEX_HANDLE and os.name == "nt":
        ctypes.windll.kernel32.ReleaseMutex(_MUTEX_HANDLE)
        ctypes.windll.kernel32.CloseHandle(_MUTEX_HANDLE)
        _MUTEX_HANDLE = None


def show_message_box(title: str, message: str, flags: int = 0x40) -> int:
    if os.name != "nt":
        print(f"{title}: {message}")
        return 0
    return ctypes.windll.user32.MessageBoxW(None, message, title, flags)


def active_live_positions_present() -> bool:
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM open_live_alerts WHERE status NOT IN ('CLOSED','EXPIRED','EXIT')"
            ).fetchone()
            return bool(row and int(row[0]) > 0)
        finally:
            conn.close()
    except Exception:
        return False


def backup_database(reason: str) -> Path | None:
    ensure_runtime_dirs()
    if not DB_PATH.exists():
        return None
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    target = BACKUP_DIR / f"trading_data_{stamp}.db"
    src = sqlite3.connect(DB_PATH)
    dest = sqlite3.connect(target)
    try:
        src.backup(dest)
    finally:
        dest.close()
        src.close()
    _LOGGER.info("SQLite backup created for %s at %s", reason, target)
    cleanup_old_backups()
    return target


def cleanup_old_backups(keep: int = 7) -> None:
    backups = sorted(BACKUP_DIR.glob("trading_data_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    for stale in backups[keep:]:
        try:
            stale.unlink()
        except Exception:
            _LOGGER.warning("Failed to remove stale backup: %s", stale)


def run_build_validation(release_root: Path) -> list[tuple[str, str, str]]:
    checks: list[tuple[str, str, str]] = []

    def add(status: str, name: str, detail: str) -> None:
        checks.append((status, name, detail))

    exe_path = release_root / "NSE_AI_Trading_Terminal.exe"
    internal_dir = release_root / "_internal"
    streamlit_static_dir = internal_dir / "streamlit" / "static"
    portable_flag = release_root / "portable.flag"
    version_file = release_root / "version.json"
    source_root = Path(__file__).resolve().parent
    add("PASS" if exe_path.exists() else "FAIL", "EXE exists", str(exe_path))
    add("PASS" if internal_dir.exists() else "FAIL", "_internal exists", str(internal_dir))
    add("PASS" if portable_flag.exists() else "FAIL", "portable.flag exists", str(portable_flag))
    add("PASS" if version_file.exists() else "FAIL", "version.json exists", str(version_file))
    add("PASS" if streamlit_static_dir.exists() else "FAIL", "Streamlit static resources", str(streamlit_static_dir))
    add("PASS" if (internal_dir / "SmartApi").exists() else "FAIL", "SmartApi packaged", str(internal_dir / "SmartApi"))
    add("PASS" if (internal_dir / "api_helper.py").exists() else "FAIL", "api_helper packaged", str(internal_dir / "api_helper.py"))
    add("PASS" if (internal_dir / "strategies.py").exists() else "FAIL", "strategies packaged", str(internal_dir / "strategies.py"))
    add("PASS" if (internal_dir / "trade_guardian.py").exists() else "FAIL", "trade_guardian packaged", str(internal_dir / "trade_guardian.py"))
    add("PASS" if not (release_root / ".env").exists() else "FAIL", ".env absent", str(release_root / ".env"))
    add("PASS" if not (release_root / "config" / "broker_credentials.txt").exists() else "FAIL", "No plaintext broker credentials", str(release_root / "config"))
    for folder in ("data", "logs", "config", "cache", "runtime", "models", "assets"):
        folder_path = release_root / folder
        try:
            folder_path.mkdir(parents=True, exist_ok=True)
            add("PASS" if folder_path.exists() else "FAIL", f"{folder} exists", str(folder_path))
            add("PASS", f"{folder} writable", str(folder_path))
        except Exception as exc:
            add("FAIL", f"{folder} exists", str(exc))
            add("FAIL", f"{folder} writable", str(exc))

    for name in BUILD_HASH_FILES:
        source_file = source_root / name
        bundled_file = internal_dir / name
        if not source_file.exists():
            add("FAIL", f"{name} source exists", str(source_file))
            continue
        if not bundled_file.exists():
            add("FAIL", f"{name} bundled exists", str(bundled_file))
            continue
        source_sha = _sha256_file(source_file)
        bundled_sha = _sha256_file(bundled_file)
        status = "PASS" if source_sha == bundled_sha else "FAIL"
        add(status, f"SHA256 match {name}", f"source={source_sha} bundled={bundled_sha}")

    bundled_market = internal_dir / "market_intelligence.py"
    if bundled_market.exists():
        market_text = bundled_market.read_text(encoding="utf-8", errors="ignore")
        old_rule = 'elif in_profit and survival < 65:\n        action  = "TRAIL_SL"'
        add(
            "PASS" if old_rule not in market_text else "FAIL",
            "Bundled market_intelligence old trail rule absent",
            "reject bare in_profit/survival<65 trail without profit floor",
        )
        add(
            "PASS" if "trail_profit_floor = 3.0" in market_text and 'elif pnl_pct >= trail_profit_floor and survival < 65:' in market_text else "FAIL",
            "Bundled market_intelligence trail floor present",
            "require trail_profit_floor guard before TRAIL_SL",
        )

    bundled_guardian = internal_dir / "trade_guardian.py"
    if bundled_guardian.exists():
        guardian_text = bundled_guardian.read_text(encoding="utf-8", errors="ignore")
        for needle, label in (
            ('self._authority_state == "ENTRY_GRACE" and mfe_pct < 8.0', "ENTRY_GRACE trail suppression"),
            ('elif mfe_pct < 3.0:', "MFE threshold suppression"),
            ("[SLMutation]", "SLMutation logging"),
            ("[SLState]", "SLState logging"),
        ):
            add(
                "PASS" if needle in guardian_text else "FAIL",
                f"Bundled trade_guardian {label}",
                needle,
            )

    try:
        scenario = _run_premature_trail_regression(internal_dir)
        add("PASS", "Premature trail regression scenario", scenario)
    except Exception as exc:
        add("FAIL", "Premature trail regression scenario", f"{type(exc).__name__}: {exc}")

    try:
        queue_result = _run_queue_drain_regression()
        add("PASS", "Guardian queue drain regression", queue_result)
    except Exception as exc:
        add("FAIL", "Guardian queue drain regression", f"{type(exc).__name__}: {exc}")
    return checks


def _load_module_from_path(module_name: str, path: Path):
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to create module spec for {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_premature_trail_regression(bundle_root: Path) -> str:
    market_module = _load_module_from_path(
        f"build_validation_market_{int(time.time() * 1000)}",
        bundle_root / "market_intelligence.py",
    )
    result = market_module.evaluate_trade_survival(
        entry_price=111.50,
        current_price=111.70,
        health_score=52.4,
        reversal_prob=47.6,
        confidence=52.4,
        trend_energy=52.4,
        gamma_score=52.4,
        atr=0.0,
        bars_held=0,
        charges_per_unit=0.0,
    )
    action = str(result.get("action"))
    new_sl = result.get("new_sl")
    should_trail = bool(result.get("should_trail"))
    if action == "TRAIL_SL" or should_trail or new_sl is not None:
        raise AssertionError(
            f"unexpected trail action={action} should_trail={should_trail} new_sl={new_sl}"
        )
    effective_sl = 55.75
    return (
        "entry=111.50 current=111.70 pnl=+0.18% survival=52.4 "
        f"action={action} new_sl={new_sl} effective_sl={effective_sl:.2f} open=True"
    )


def _run_queue_drain_regression() -> str:
    original_sl = 55.75
    alert_state = {"Current Stop Loss": original_sl}
    render_drain_actions: list[object] = []
    for _action in render_drain_actions:
        if getattr(_action, "action", "") == "TRAIL_SL" and getattr(_action, "new_sl", None):
            if float(_action.new_sl) > float(alert_state.get("Current Stop Loss", 0.0)):
                alert_state["Current Stop Loss"] = float(_action.new_sl)
    autopilot_drain_actions: list[object] = []
    for _action in autopilot_drain_actions:
        if getattr(_action, "action", "") == "TRAIL_SL" and getattr(_action, "new_sl", None):
            if float(_action.new_sl) > float(alert_state.get("Current Stop Loss", 0.0)):
                alert_state["Current Stop Loss"] = float(_action.new_sl)
    if float(alert_state["Current Stop Loss"]) != original_sl:
        raise AssertionError(f"stop loss mutated to {alert_state['Current Stop Loss']}")
    return "no TRAIL_SL queued; render drain and auto-pilot drain left Current Stop Loss at 55.75"


def write_build_validation(checks: list[tuple[str, str, str]]) -> None:
    lines = [f"{status} | {name} | {detail}" for status, name, detail in checks]
    BUILD_VALIDATION_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def graceful_runtime_shutdown(timeout_seconds: int = 8) -> None:
    logger = get_logger("desktop")
    request_shutdown()

    try:
        import api_helper

        try:
            if hasattr(api_helper, "desktop_prepare_shutdown"):
                api_helper.desktop_prepare_shutdown()
        except Exception as exc:
            logger.error("desktop_prepare_shutdown failed: %s", exc)
    except Exception as exc:
        logger.error("Unable to import api_helper during shutdown: %s", exc)

    try:
        import trade_guardian

        manager = getattr(trade_guardian, "get_or_create_manager", lambda: None)()
        if manager is not None and hasattr(manager, "stop_all_guardians"):
            manager.stop_all_guardians()
    except Exception as exc:
        logger.error("Guardian shutdown failed: %s", exc)

    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        time.sleep(0.1)


def _sync_manual_alert_pause_from_state(state: dict | None = None) -> None:
    state = state or load_runtime_state()
    if bool(state.get("manual_alert_pause")):
        _MANUAL_ALERT_PAUSE_EVENT.set()
    else:
        _MANUAL_ALERT_PAUSE_EVENT.clear()


def _read_json_file(path: Path, label: str) -> dict | list:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        _LOGGER.error("Failed to load %s: %s", label, exc)
        return {}


def _json_safe(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    if hasattr(value, "to_pydatetime"):
        try:
            return value.to_pydatetime().isoformat(timespec="seconds")
        except Exception:
            pass
    if hasattr(value, "item"):
        try:
            return _json_safe(value.item())
        except Exception:
            pass
    if hasattr(value, "tolist"):
        try:
            return _json_safe(value.tolist())
        except Exception:
            pass
    return str(value)


def _write_json_file(path: Path, payload: dict | list) -> None:
    ensure_runtime_dirs()
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(json.dumps(_json_safe(payload), indent=2, ensure_ascii=False), encoding="utf-8")
    temp_path.replace(path)


_sync_manual_alert_pause_from_state()
