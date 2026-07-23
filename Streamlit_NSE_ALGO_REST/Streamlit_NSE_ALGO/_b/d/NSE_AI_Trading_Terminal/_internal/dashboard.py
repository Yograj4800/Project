"""
dashboard.py - HFT Pro Terminal — NIFTY 50 Algo Trading Dashboard
Run with:  streamlit run dashboard.py

v3 FIXES:
  - API Connection Status panel with live diagnostics in sidebar
  - "Test Connection" button that shows every login step
  - Stale alerts (previous day) auto-cleared on startup
  - CE/PE ATM now uses live LTP for spot_val, not stale DB close
  - API retry logs shown inline in Live Control with color coding
  - All "Offline" messages replaced with detailed error diagnostics
"""
import sys
import os

# ── asyncio compatibility fixes (MUST be first, before any streamlit imports) ──
# Python 3.10-3.13 on Windows uses ProactorEventLoop which is incompatible
# with many WebSocket libraries. Switch to SelectorEventLoop which works with all.
# nest_asyncio patches the event loop to allow nested calls inside Streamlit reruns.
# Without these, you get: RuntimeError: Event loop is closed
import asyncio
if sys.platform == "win32":
    try:
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    except AttributeError:
        pass   # Python < 3.7 — no WindowsSelectorEventLoopPolicy

try:
    import nest_asyncio
    nest_asyncio.apply()
except ImportError:
    pass   # run: pip install nest-asyncio

# ── ALWAYS load from this script's own directory first ──────────────────────
# sys.path.insert(0) ensures local api_helper.py is found BEFORE any installed
# SmartBot package — fixes "Offline (credentials not configured)" caused by
# the old SmartBot.Algo_V2_Fixed.api_helper being imported instead of this one.
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import sys
import asyncio

# ── Windows asyncio event loop fix ───────────────────────────────────────────
# Python 3.12+ on Windows defaults to ProactorEventLoop which raises
#   "RuntimeError: Event loop is closed"
# on Ctrl+C / app shutdown. This is cosmetic (no data loss) but alarming.
# WindowsSelectorEventLoopPolicy uses the older SelectorEventLoop which
# closes cleanly. Safe for our use case (no async subprocesses).
if sys.platform == "win32":
    try:
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    except AttributeError:
        pass  # Older Python — policy not available, skip silently

import streamlit as st
from streamlit.runtime.scriptrunner import get_script_run_ctx
import pandas as pd
import numpy as np
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import sqlite3
import time
import re
import inspect
import threading
import unicodedata
import uuid
import json
import hashlib
from datetime import datetime, timezone, timedelta

# Direct local imports — never fall back to SmartBot package
import api_helper
import strategies
from authority_engine import (
    GlobalAuthorityMode,
    GlobalAuthorityState,
    IndividualAuthorityMode,
    normalize_global_mode,
    normalize_individual_mode,
)
from backtesting_metrics import BacktestMetrics
from desktop_logging import configure_logging, get_logger
from desktop_runtime import (
    NOT_WIRED_MOBILE_CONTROLS,
    SUPPORTED_MOBILE_CONTROLS,
    alerts_paused,
    claim_pending_control_requests,
    collect_build_identity,
    get_authority_runtime_state,
    list_control_requests,
    load_runtime_state,
    load_version_metadata,
    manual_alert_pause_enabled,
    record_authority_mode_request,
    recover_active_trading,
    save_mobile_status,
    set_manual_alert_pause,
    update_authority_runtime_state,
    update_control_request,
)
from fo_strategies import get_fo_presets, analyze_fo_payoff
from runtime_paths import API_LOG_PATH, DB_PATH, ENGINE_LOG_PATH, ERROR_LOG_PATH, GUARDIAN_LOG_PATH

# Trade Guardian Bot — one monitoring thread per active alert
try:
    from trade_guardian import get_or_create_manager, calculate_fo_charges
    GUARDIAN_AVAILABLE = True
except ImportError:
    GUARDIAN_AVAILABLE = False
    def get_or_create_manager(): return None
    def calculate_fo_charges(*a, **kw): return {"total": 0, "per_unit": 0, "breakeven_price": 0}

# Market Cache — background thread for live prices (no API calls in render loop)
# This is the fix for "ATM refresh freezes entire UI". The dashboard reads prices
# from this cache instead of calling AngelOne APIs during st.rerun() cycles.
try:
    from market_cache import get_market_cache as _get_mc
    _MC = _get_mc()   # auto-starts daemon thread
except Exception:
    _MC = None

configure_logging()
_DASHBOARD_LOGGER = get_logger("engine")


def _log_build_info_once() -> None:
    try:
        if st.session_state.get("_build_info_logged"):
            return
        version_meta = load_version_metadata()
        build_info = collect_build_identity()
        try:
            query_params = st.query_params
        except Exception:
            query_params = {}
        app_mode = "DESKTOP" if query_params.get("desktop_build") else "WEB"
        _DASHBOARD_LOGGER.info(
            "[BuildInfo] build_timestamp=%s git_commit=%s dashboard_sha=%s trade_guardian_sha=%s market_intelligence_sha=%s authority_engine_sha=%s app_mode=%s dashboard_path=%s api_helper_path=%s cwd=%s build_version=%s strategy_sync_version=%s api_log_path=%s guardian_log_path=%s engine_log_path=%s error_log_path=%s",
            build_info.get("build_timestamp", "unknown"),
            build_info.get("git_commit", "unknown"),
            build_info.get("dashboard_sha", "unknown"),
            build_info.get("trade_guardian_sha", "unknown"),
            build_info.get("market_intelligence_sha", "unknown"),
            build_info.get("authority_engine_sha", "unknown"),
            app_mode,
            os.path.abspath(__file__),
            os.path.abspath(api_helper.__file__),
            os.getcwd(),
            version_meta.get("Desktop Build Version", version_meta.get("desktop_build_version", "unknown")),
            getattr(api_helper, "STRATEGY_SYNC_VERSION", "unknown"),
            str(API_LOG_PATH),
            str(GUARDIAN_LOG_PATH),
            str(ENGINE_LOG_PATH),
            str(ERROR_LOG_PATH),
        )
        st.session_state["_build_info_logged"] = True
    except Exception:
        pass


_log_build_info_once()
try:
    st.session_state["_main_rerun_id"] = int(st.session_state.get("_main_rerun_id", 0) or 0) + 1
except Exception:
    pass


def _mobile_float(value, default: float = 0.0) -> float:
    try:
        if value in (None, "", "—"):
            return default
        if isinstance(value, str):
            cleaned = value.replace("₹", "").replace(",", "").replace("%", "").replace("+", "").strip()
            if not cleaned:
                return default
            value = cleaned
        return float(value)
    except Exception:
        return default


def _mobile_pick(mapping: dict, *keys, default=None):
    for key in keys:
        if key in mapping and mapping.get(key) not in (None, "", "—"):
            return mapping.get(key)
    return default


def _mobile_iso(value) -> str | None:
    if value is None:
        return None
    try:
        if hasattr(value, "to_pydatetime"):
            value = value.to_pydatetime()
        if isinstance(value, datetime):
            return value.isoformat(timespec="seconds")
    except Exception:
        return str(value)
    return str(value)


def _mobile_age_seconds(value) -> float | None:
    if value in (None, "", "—"):
        return None


def _ui_session_id() -> str:
    session_id = str(st.session_state.get("_ui_session_id", "") or "")
    if not session_id:
        session_id = uuid.uuid4().hex[:12]
        st.session_state["_ui_session_id"] = session_id
    return session_id
    try:
        if hasattr(value, "to_pydatetime"):
            value = value.to_pydatetime()
        if isinstance(value, datetime):
            return max(0.0, (datetime.now(value.tzinfo) - value).total_seconds()) if value.tzinfo else max(0.0, (datetime.now() - value).total_seconds())
        parsed = datetime.fromisoformat(str(value))
        return max(0.0, (datetime.now(parsed.tzinfo) - parsed).total_seconds()) if parsed.tzinfo else max(0.0, (datetime.now() - parsed).total_seconds())
    except Exception:
        return None


def _mobile_strategy_summary() -> dict:
    summary = {
        "total": 13,
        "healthy": 0,
        "slow": 0,
        "stuck": 0,
        "blocked": 0,
        "error": 0,
        "cycle_age_seconds": None,
        "cycle_runtime_ms": 0.0,
        "cycle_count": 0,
        "engine_error": "",
        "items": [],
    }
    _se = st.session_state.get("_live_strategy_signal", {}) or {}
    matrix = _se.get("matrix", {}) or {}
    summary["total"] = max(13, len(matrix) or 0)
    summary["cycle_runtime_ms"] = float(_se.get("runtime_ms", 0) or 0.0)
    summary["cycle_count"] = int(_se.get("cycle_count", 0) or 0)
    summary["engine_error"] = str(_se.get("engine_error", "") or "")
    summary["cycle_age_seconds"] = _mobile_age_seconds(datetime.fromtimestamp(_se.get("last_cycle_ts", 0))) if _se.get("last_cycle_ts") else None

    for name, data in matrix.items():
        status = str(data.get("status", "WAITING") or "WAITING").upper()
        input_health = str(data.get("input_health", "FRESH") or "FRESH").upper()
        execution_health = str(data.get("execution_health", "HEALTHY") or "HEALTHY").upper()
        action = str(data.get("action", "WAIT") or "WAIT").upper()
        if status == "ERROR" or execution_health == "ERROR":
            bucket = "error"
        elif status == "BLOCKED" or input_health in {"STALE", "MISSING", "INSUFFICIENT_ROWS"}:
            bucket = "blocked"
        elif execution_health in {"STUCK", "FROZEN"}:
            bucket = "stuck"
        elif execution_health == "SLOW":
            bucket = "slow"
        else:
            bucket = "healthy"
        summary[bucket] += 1
        summary["items"].append(
            {
                "strategy": name,
                "status": status,
                "input_health": input_health,
                "execution_health": execution_health,
                "action": action,
                "setup_progress": int(data.get("setup_progress", 0) or 0),
                "signal": str(data.get("signal", "") or ""),
            }
        )
    return summary


def _mobile_guardian_summary() -> dict:
    result = {
        "status": "UNKNOWN",
        "active_count": 0,
        "watchdog_running": False,
        "watchdog_restarts": 0,
        "cycle_age_seconds": None,
        "items": [],
    }
    if not GUARDIAN_AVAILABLE:
        result["status"] = "INACTIVE"
        return result
    try:
        manager = st.session_state.get("guardian_manager") or get_or_create_manager()
    except Exception:
        manager = None
    if manager is None:
        result["status"] = "INACTIVE"
        return result

    statuses = manager.get_all_status() if hasattr(manager, "get_all_status") else {}
    result["active_count"] = int(getattr(manager, "active_count", 0) or 0)
    result["watchdog_running"] = bool(getattr(manager, "watchdog_running", False))
    result["watchdog_restarts"] = int(getattr(manager, "watchdog_restarts", 0) or 0)
    items = []
    for contract, status in (statuses or {}).items():
        checks = int(status.get("checks", 0) or 0)
        op_health = dict(status.get("operational_health", {}) or {})
        degraded_metrics = list(status.get("degraded_metrics", []) or [])
        items.append(
            {
                "contract": contract,
                "running": bool(status.get("running")),
                "checks": checks,
                "runtime_min": status.get("runtime_min"),
                "health": status.get("health"),
                "survival": status.get("survival"),
                "action": status.get("action"),
                "live_price": status.get("live_price"),
                "pnl_pct": status.get("pnl_pct"),
                "decay_label": status.get("decay_label"),
                "decay_exit": bool(status.get("decay_exit")),
                "authority_state": status.get("authority_state", "UNKNOWN"),
                "configured_authority_mode": status.get("configured_authority_mode", "ADVISORY"),
                "effective_authority_mode": status.get("effective_authority_mode", "ADVISORY"),
                "authority_shadow_mode": bool(status.get("authority_shadow_mode", True)),
                "authority_risk_score": int(status.get("authority_risk_score", 0) or 0),
                "individual_authority_decision": status.get("individual_authority_decision"),
                "operational_health": op_health,
                "health_valid": bool(status.get("health_valid", False)),
                "survival_valid": bool(status.get("survival_valid", False)),
                "risk_engine_degraded": bool(status.get("risk_engine_degraded", False)),
                "degraded_metrics": degraded_metrics,
                "health_reason": str((((status.get("analysis", {}) or {}).get("health_score", {}) or {}).get("reason", "")) or ""),
                "survival_reason": str((((status.get("analysis", {}) or {}).get("survival_score", {}) or {}).get("reason", "")) or ""),
                "price_source": status.get("price_source", "UNKNOWN"),
                "price_age_sec": status.get("price_age_sec"),
                "last_guardian_check_age_sec": status.get("last_guardian_check_age_sec"),
                "last_analysis_age_sec": status.get("last_analysis_age_sec"),
                "last_authority_eval_age_sec": status.get("last_authority_eval_age_sec"),
                "last_control_ack": status.get("last_control_ack", {}),
            }
        )
    result["items"] = items
    if any(str((item.get("operational_health", {}) or {}).get("status", "")) == "ACTIVE" for item in items):
        result["status"] = "ACTIVE"
    elif any(str((item.get("operational_health", {}) or {}).get("status", "")) in {"DEGRADED", "STALE"} for item in items):
        result["status"] = "DEGRADED"
    elif items:
        result["status"] = "STALE"
    else:
        result["status"] = "INACTIVE"
    return result


def _guardian_metric_payload(value, *, valid: bool, reason: str = "") -> dict:
    fallback = value not in (None, "", "N/A")
    if valid and fallback:
        display = f"{value}/100"
    elif fallback:
        display = f"{value} fallback"
    else:
        display = "DEGRADED"
    return {
        "value": value,
        "valid": bool(valid),
        "reason": str(reason or ""),
        "display": display,
    }


def _authority_restored_trade_state(contract: str) -> dict:
    states = st.session_state.get("_authority_trade_states", {}) or {}
    state = states.get(contract, {})
    return state if isinstance(state, dict) else {}


def _mobile_active_alerts() -> list[dict]:
    alerts = []
    guardian_by_contract = {item.get("contract"): item for item in _mobile_guardian_summary().get("items", [])}
    lot_size_default = int(st.session_state.get("_lot_size", getattr(api_helper, "NIFTY_LOT_SIZE", 75)) or 75)
    for contract, state in (st.session_state.get("open_live_alerts", {}) or {}).items():
        entry = _mobile_float(_mobile_pick(state, "Entry", "entry", default=0.0))
        stop_loss = _mobile_float(_mobile_pick(state, "Stop Loss", "SL", "stop_loss", default=0.0))
        sl_components = _alert_sl_components(state, contract)
        trail_stop_loss = sl_components["effective_sl"]
        target = _mobile_float(_mobile_pick(state, "Target", "target", default=0.0))
        current_target = _mobile_float(_mobile_pick(state, "Current Target", "current_target", default=target))
        current_price = _mobile_float(_mobile_pick(state, "Current Price", "current_price", default=entry))
        price_source = "STATE"
        if _MC:
            live_price, live_source = _MC.get_alert_price(contract)
            if live_price and live_price > 0:
                current_price = float(live_price)
                price_source = str(live_source or "CACHE")
        lots = int(_mobile_pick(state, "_lots", "Lots", default=1) or 1)
        lot_size = int(_mobile_pick(state, "_lot_size", "Lot Size", default=lot_size_default) or lot_size_default)
        quantity = max(1, lots * lot_size)
        pnl_inr = (current_price - entry) * quantity if entry > 0 else 0.0
        guardian = guardian_by_contract.get(contract, {})
        health_metric = _guardian_metric_payload(
            guardian.get("health", _mobile_pick(state, "Health Score", "health_score", default=None)),
            valid=bool(guardian.get("health_valid", False)),
            reason=str(guardian.get("health_reason", "") or ""),
        )
        survival_metric = _guardian_metric_payload(
            guardian.get("survival", _mobile_pick(state, "Survival Score", "survival_score", default=None)),
            valid=bool(guardian.get("survival_valid", False)),
            reason=str(guardian.get("survival_reason", "") or ""),
        )
        trade_id, alert_id = _authoritative_trade_ids(contract, state)
        alerts.append(
            {
                "contract": contract,
                "trade_id": trade_id,
                "alert_id": alert_id,
                "option_type": "CE" if contract.endswith("CE") else "PE" if contract.endswith("PE") else "",
                "strategy": str(_mobile_pick(state, "Strategy", "strategy", default="") or ""),
                "direction": str(_mobile_pick(state, "Signal", "signal", default="") or ""),
                "status": str(_mobile_pick(state, "Status", "status", default="OPEN") or ""),
                "entry_price": entry,
                "current_price": current_price,
                "price_source": price_source,
                "stop_loss": sl_components["original_hard_sl"] or stop_loss,
                "trail_stop_loss": trail_stop_loss,
                "manual_sl": sl_components["manual_sl"],
                "guardian_dynamic_sl": sl_components["guardian_dynamic_sl"],
                "authority_protection_sl": sl_components["authority_protection_sl"],
                "effective_sl": sl_components["effective_sl"],
                "target": target,
                "current_target": current_target,
                "current_pnl_inr": pnl_inr,
                "health_score": health_metric["value"],
                "survival_score": survival_metric["value"],
                "health_metric": health_metric,
                "survival_metric": survival_metric,
                "confidence_score": _mobile_pick(state, "Confidence Score", "Confidence", "confidence", default=None),
                "guardian_state": guardian.get("action") or _mobile_pick(state, "Guardian Action", "guardian_action", default="UNKNOWN"),
                "guardian_running": bool(guardian.get("running", False)),
                "guardian_operational_status": str((guardian.get("operational_health", {}) or {}).get("status", "UNKNOWN") or "UNKNOWN"),
                "guardian_risk_engine_degraded": bool(guardian.get("risk_engine_degraded", False)),
                "guardian_degraded_metrics": list(guardian.get("degraded_metrics", []) or []),
                "guardian_price_source": guardian.get("price_source"),
                "guardian_price_age_sec": guardian.get("price_age_sec"),
                "price_last_update_age_sec": guardian.get("price_age_sec"),
                "guardian_last_check_age_sec": guardian.get("last_guardian_check_age_sec"),
                "authority_last_eval_age_sec": guardian.get("last_authority_eval_age_sec"),
                "control_ack_status": str((guardian.get("last_control_ack", {}) or {}).get("ack_status", "IDLE") or "IDLE"),
                "entry_time": _mobile_pick(state, "Arrival Time", "arrival_time", "last_update", default=""),
                "last_update": _mobile_pick(state, "last_update", "Last Update", default=""),
                "summary": str(_mobile_pick(state, "Summary", "summary", default="") or ""),
            }
        )
    return alerts


def _mobile_realized_pnl_summary() -> dict:
    today = datetime.now().strftime("%Y-%m-%d")
    summary = {
        "realized_inr": 0.0,
        "trade_count": 0,
        "wins": 0,
        "losses": 0,
        "win_rate": None,
        "history": [],
    }
    try:
        conn = sqlite3.connect(api_helper.DB_FILE, timeout=3)
        try:
            rows = conn.execute(
                """
                SELECT contract, strategy, status, entry_price, exit_price, profit_inr, profit_pct, entry_time, exit_time
                FROM trade_history
                WHERE trade_date = ?
                ORDER BY id DESC
                LIMIT 50
                """,
                (today,),
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        rows = []
    history = []
    realized = wins = losses = 0
    for row in rows:
        contract, strategy_name, status, entry_price, exit_price, profit_inr, profit_pct, entry_time, exit_time = row
        pnl = _mobile_float(profit_inr)
        realized += pnl
        wins += 1 if pnl > 0 else 0
        losses += 1 if pnl < 0 else 0
        history.append(
            {
                "time": exit_time or entry_time or "",
                "contract": contract,
                "strategy": strategy_name,
                "entry": _mobile_float(entry_price),
                "exit": _mobile_float(exit_price),
                "pnl_inr": pnl,
                "pnl_pct": _mobile_float(profit_pct),
                "status": status,
            }
        )
    trade_count = len(history)
    summary.update(
        {
            "realized_inr": realized,
            "trade_count": trade_count,
            "wins": wins,
            "losses": losses,
            "win_rate": round((wins / trade_count) * 100, 1) if trade_count else None,
            "history": history,
        }
    )
    return summary


def _mobile_pnl_summary(active_alerts: list[dict]) -> dict:
    realized = _mobile_realized_pnl_summary()
    unrealized = sum(_mobile_float(item.get("current_pnl_inr")) for item in active_alerts)
    return {
        "realized_inr": realized["realized_inr"],
        "unrealized_inr": unrealized,
        "total_inr": realized["realized_inr"] + unrealized,
        "trade_count": realized["trade_count"],
        "wins": realized["wins"],
        "losses": realized["losses"],
        "win_rate": realized["win_rate"],
        "active_positions": len(active_alerts),
        "history": realized["history"],
    }


def _authority_equity_session(pnl_summary: dict) -> dict:
    today = datetime.now().strftime("%Y-%m-%d")
    runtime = get_authority_runtime_state()
    saved_date = str(runtime.get("daily_equity_session_date", "") or "")
    saved_peak = float(runtime.get("daily_peak_equity", 0.0) or 0.0)
    saved_start = float(runtime.get("daily_start_equity", 0.0) or 0.0)
    current_equity = float(pnl_summary.get("total_inr", 0.0) or 0.0)
    if saved_date != today:
        saved_start = current_equity
        saved_peak = current_equity
    daily_peak_equity = max(saved_peak, current_equity)
    daily_drawdown_rs = max(0.0, daily_peak_equity - current_equity)
    daily_drawdown_pct = round((daily_drawdown_rs / daily_peak_equity) * 100.0, 2) if daily_peak_equity > 0 else 0.0
    return {
        "daily_equity_session_date": today,
        "daily_start_equity": round(saved_start, 2),
        "daily_peak_equity": round(daily_peak_equity, 2),
        "current_equity": round(current_equity, 2),
        "daily_drawdown_rs": round(daily_drawdown_rs, 2),
        "daily_drawdown_pct": round(daily_drawdown_pct, 2),
    }


def _mobile_current_ws_symbols() -> list[str]:
    symbols = ["NIFTY 50", "NIFTY", str(st.session_state.get("_selected_asset", "NIFTY 50") or "NIFTY 50")]
    if _MC:
        cache = _MC.get_all()
        for key in ("ce_target", "pe_target"):
            value = str(cache.get(key, "") or "").strip()
            if value:
                symbols.append(value)
    symbols.extend(list((st.session_state.get("open_live_alerts", {}) or {}).keys()))
    deduped = []
    seen = set()
    for symbol in symbols:
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        deduped.append(symbol)
    return deduped


def _run_sync_feed_action(symbol_name: str, timeframe_key: str, *, source: str = "desktop") -> tuple[bool, str]:
    symbol_name = str(symbol_name or "NIFTY 50").strip() or "NIFTY 50"
    timeframe_key = str(timeframe_key or "5m").strip() or "5m"
    try:
        val, src = _get_live_price_cache_first(symbol_name, max_ws_age=15.0, allow_rest=True)
        if val and val > 0:
            st.session_state.live_price_val = f"₹{float(val):,.2f} ({src})"
    except Exception:
        pass

    active_contracts = list((st.session_state.get("open_live_alerts", {}) or {}).keys())
    if active_contracts:
        recovery = recover_active_trading(
            open_contracts=active_contracts,
            selected_asset=symbol_name,
            timeframe_key=timeframe_key,
        )
        if not recovery.get("success", False):
            return False, str(recovery.get("reason", "open_trade_recovery_incomplete"))

    fetch_and_update_tickers()
    fetch_days = 15 if timeframe_key in ("1m", "3m", "5m") else 30
    ok, msg = api_helper.fetch_and_save_historical_data(
        symbol_name,
        timeframe_key=timeframe_key,
        days=fetch_days,
    )
    if ok:
        _log(f"[MobileControl] source={source} sync_feed_ok symbol={symbol_name} tf={timeframe_key} msg={msg}")
        return True, f"Synced {symbol_name} [{timeframe_key}]"
    _log(f"[MobileControl] source={source} sync_feed_failed symbol={symbol_name} tf={timeframe_key} msg={msg}")
    return False, msg


def _control_ack_fields(
    *,
    request_payload: dict,
    requested_value,
    applied_value,
    effective_value,
    result: str,
    error: str = "",
    extra: dict | None = None,
) -> dict:
    payload = {
        "requested_value": requested_value,
        "requested_action": request_payload.get("reason") or request_payload.get("request_type") or "",
        "applied_value": applied_value,
        "effective_value": effective_value,
        "ack": "ACKED",
        "ack_at": datetime.now().isoformat(timespec="seconds"),
        "result": result,
        "error": error,
    }
    if extra:
        payload.update(extra)
    return payload


def _authoritative_trade_ids(contract: str, alert: dict) -> tuple[str, str]:
    trade_id = str(
        alert.get("alert_uuid")
        or alert.get("UUID")
        or alert.get("Alert ID")
        or alert.get("Trade ID")
        or contract
    ).strip()
    alert_id = str(
        alert.get("alert_uuid")
        or alert.get("Alert ID")
        or alert.get("UUID")
        or trade_id
    ).strip()
    return trade_id, alert_id


def _resolve_authoritative_open_alert(request_payload: dict) -> tuple[str, dict | None]:
    contract = str(request_payload.get("contract", "") or "").strip()
    trade_id = str(request_payload.get("trade_id", "") or "").strip()
    alert_id = str(request_payload.get("alert_id", "") or "").strip()
    candidates = {}
    candidates.update(dict(st.session_state.get("open_live_alerts", {}) or {}))
    try:
        candidates.update(api_helper.load_open_live_alerts(today_only=True))
    except Exception:
        pass
    if contract and contract in candidates:
        return contract, dict(candidates.get(contract) or {})
    for candidate_contract, alert in candidates.items():
        current_trade_id, current_alert_id = _authoritative_trade_ids(candidate_contract, alert)
        if trade_id and trade_id == current_trade_id:
            return candidate_contract, dict(alert or {})
        if alert_id and alert_id == current_alert_id:
            return candidate_contract, dict(alert or {})
    return contract, None


def _guardian_bot_for(contract: str):
    if not GUARDIAN_AVAILABLE:
        return None
    try:
        manager = st.session_state.get("guardian_manager") or get_or_create_manager()
        return manager._guardians.get(contract) if manager else None
    except Exception:
        return None


def _alert_sl_components(alert: dict, contract: str) -> dict:
    bot = _guardian_bot_for(contract)
    original_hard_sl = _safe_float(alert.get("Stop Loss", 0) or 0)
    guardian_dynamic_sl = max(
        original_hard_sl,
        _safe_float(alert.get("Guardian Dynamic SL", 0) or 0),
        _safe_float(getattr(bot, "current_sl", 0.0) or 0.0),
    )
    manual_sl = _safe_float(alert.get("Manual SL", 0) or 0)
    authority_protection_sl = _safe_float(alert.get("Authority Protection SL", 0) or 0)
    effective_sl = max(original_hard_sl, guardian_dynamic_sl, manual_sl, authority_protection_sl)
    return {
        "original_hard_sl": round(original_hard_sl, 2),
        "guardian_dynamic_sl": round(guardian_dynamic_sl, 2),
        "manual_sl": round(manual_sl, 2),
        "authority_protection_sl": round(authority_protection_sl, 2),
        "effective_sl": round(effective_sl, 2),
        "bot": bot,
    }


def _apply_effective_sl_state(
    alert: dict,
    contract: str,
    *,
    source: str,
    manual_sl=None,
    guardian_dynamic_sl=None,
    authority_protection_sl=None,
) -> dict:
    if manual_sl is not None:
        alert["Manual SL"] = round(_safe_float(manual_sl), 2)
    if guardian_dynamic_sl is not None:
        alert["Guardian Dynamic SL"] = round(_safe_float(guardian_dynamic_sl), 2)
    if authority_protection_sl is not None:
        alert["Authority Protection SL"] = round(_safe_float(authority_protection_sl), 2)
    components = _alert_sl_components(alert, contract)
    alert["Original Hard SL"] = components["original_hard_sl"]
    alert["Guardian Dynamic SL"] = components["guardian_dynamic_sl"]
    alert["Manual SL"] = components["manual_sl"] if components["manual_sl"] > 0 else 0.0
    alert["Authority Protection SL"] = components["authority_protection_sl"] if components["authority_protection_sl"] > 0 else 0.0
    alert["Current Stop Loss"] = components["effective_sl"]
    bot = components.get("bot")
    if bot is not None:
        try:
            bot.current_sl = max(float(getattr(bot, "current_sl", 0.0) or 0.0), float(components["effective_sl"]))
            if hasattr(bot, "_log_sl_state"):
                bot._log_sl_state(
                    source=source,
                    original_hard_sl=components["original_hard_sl"],
                    guardian_dynamic_sl=components["guardian_dynamic_sl"],
                    manual_sl=components["manual_sl"] if components["manual_sl"] > 0 else None,
                    authority_protection_sl=components["authority_protection_sl"] if components["authority_protection_sl"] > 0 else None,
                )
        except Exception as exc:
            _log(f"[ManualSLChange] contract={contract} sync_failed={type(exc).__name__}: {exc}")
    return components


def _persist_open_alert_state(contract: str, alert: dict) -> None:
    st.session_state.setdefault("open_live_alerts", {})
    st.session_state["open_live_alerts"][contract] = alert
    api_helper.save_alert_full_state(alert)


def _resolve_fresh_trade_price(contract: str, alert: dict) -> dict:
    fallback_price = _safe_float(alert.get("Current Price", alert.get("Entry", 0)))
    try:
        resolved = api_helper.resolve_live_price(
            contract,
            max_ws_age_sec=5.0,
            allow_rest_fallback=True,
            rest_min_interval_sec=0.0,
            allow_db_stale=False,
        )
    except Exception as exc:
        return {
            "price": fallback_price,
            "source": "STATE",
            "age_sec": None,
            "is_fresh": False,
            "error": f"{type(exc).__name__}: {exc}",
        }
    price = _safe_float(resolved.get("price", fallback_price) or fallback_price)
    return {
        "price": price,
        "source": str(resolved.get("source", "STATE") or "STATE"),
        "age_sec": resolved.get("age_sec"),
        "is_fresh": bool(resolved.get("is_fresh", False) and price > 0),
        "error": "",
    }


def _request_manual_exit(request_payload: dict, request_id: str) -> tuple[str, str, dict]:
    contract, alert = _resolve_authoritative_open_alert(request_payload)
    if not alert:
        return "REJECTED", "ALREADY_CLOSED", _control_ack_fields(
            request_payload=request_payload,
            requested_value="EXIT_TRADE",
            applied_value="REJECTED",
            effective_value="CLOSED",
            result="REJECTED",
            error="ALREADY_CLOSED",
            extra={"contract": contract},
        )
    if str(alert.get("Status", "OPEN")).upper() not in {"OPEN", "TRAILING", "HOLDING", "TARGET READY"}:
        return "REJECTED", "ALREADY_CLOSED", _control_ack_fields(
            request_payload=request_payload,
            requested_value="EXIT_TRADE",
            applied_value="REJECTED",
            effective_value=str(alert.get("Status", "UNKNOWN")),
            result="REJECTED",
            error="ALREADY_CLOSED",
            extra={"contract": contract},
        )

    trade_id, alert_id = _authoritative_trade_ids(contract, alert)
    price_info = _resolve_fresh_trade_price(contract, alert)
    trading_mode = "PAPER" if api_helper.is_paper_trading() else "LIVE"
    lots = int(alert.get("_lots", 1) or 1)
    lot_size = int(alert.get("_lot_size", api_helper.NIFTY_LOT_SIZE) or api_helper.NIFTY_LOT_SIZE)
    _log(
        f"[MobileTradeControlRequest] request_id={request_id} type=EXIT_TRADE trade_id={trade_id} "
        f"contract={contract} requested_value=EXIT_TRADE requested_at={request_payload.get('requested_at') or datetime.now().isoformat(timespec='seconds')}"
    )
    exec_result = {
        "success": True,
        "order_id": "PAPER-SIM" if trading_mode == "PAPER" else "",
        "error": "",
        "paper_mode": trading_mode == "PAPER",
    }
    try:
        exec_result = api_helper.execute_market_exit(
            contract,
            lots=lots,
            lot_size=lot_size,
            entry_price=_safe_float(alert.get("Entry", 0)),
            exit_price=_safe_float(price_info.get("price", 0)),
            reason="MANUAL_MOBILE_EXIT",
        )
    except Exception as exc:
        exec_result = {"success": False, "order_id": "", "error": f"{type(exc).__name__}: {exc}", "paper_mode": trading_mode == "PAPER"}
    if trading_mode == "LIVE" and not exec_result.get("success"):
        message = str(exec_result.get("error") or "LIVE_EXIT_FAILED")
        return "FAILED", message, _control_ack_fields(
            request_payload=request_payload,
            requested_value="EXIT_TRADE",
            applied_value="BROKER_EXIT_FAILED",
            effective_value="OPEN",
            result="FAILED",
            error=message,
            extra={
                "contract": contract,
                "trade_id": trade_id,
                "alert_id": alert_id,
                "price_source": price_info.get("source"),
                "price_age_sec": price_info.get("age_sec"),
                "trading_mode": trading_mode,
            },
        )

    exit_price = _safe_float(price_info.get("price", alert.get("Current Price", alert.get("Entry", 0))))
    alert["Current Price"] = exit_price
    close_reason = f"MANUAL_MOBILE_EXIT at ₹{exit_price:.2f}"
    if exec_result.get("order_id"):
        close_reason += f" | Order {exec_result.get('order_id')}"
    _close_live_alert(contract, alert, close_reason, cooldown_minutes=_configured_reentry_cooldown_mins())
    _log(
        f"[ManualExit] trade_id={trade_id} contract={contract} mode={trading_mode} "
        f"price_source={price_info.get('source')} price_age={price_info.get('age_sec')} result=SUCCESS"
    )
    return "SUCCESS", close_reason, _control_ack_fields(
        request_payload=request_payload,
        requested_value="EXIT_TRADE",
        applied_value="EXIT_EXECUTED",
        effective_value="CLOSED",
        result="SUCCESS",
        extra={
            "contract": contract,
            "trade_id": trade_id,
            "alert_id": alert_id,
            "price_source": price_info.get("source"),
            "price_age_sec": price_info.get("age_sec"),
            "trading_mode": trading_mode,
            "exit_price": round(exit_price, 2),
            "exit_time": datetime.now().isoformat(timespec="seconds"),
        },
    )


def _request_manual_sl_raise(request_payload: dict, request_id: str) -> tuple[str, str, dict]:
    contract, alert = _resolve_authoritative_open_alert(request_payload)
    if not alert:
        return "REJECTED", "ALREADY_CLOSED", _control_ack_fields(
            request_payload=request_payload,
            requested_value=request_payload.get("requested_sl"),
            applied_value="REJECTED",
            effective_value="CLOSED",
            result="REJECTED",
            error="ALREADY_CLOSED",
            extra={"contract": contract},
        )
    if str(alert.get("Status", "OPEN")).upper() not in {"OPEN", "TRAILING", "HOLDING", "TARGET READY"}:
        return "REJECTED", "ALREADY_CLOSED", _control_ack_fields(
            request_payload=request_payload,
            requested_value=request_payload.get("requested_sl"),
            applied_value="REJECTED",
            effective_value=str(alert.get("Status", "UNKNOWN")),
            result="REJECTED",
            error="ALREADY_CLOSED",
            extra={"contract": contract},
        )

    trade_id, alert_id = _authoritative_trade_ids(contract, alert)
    requested_sl = round(_safe_float(request_payload.get("requested_sl", 0) or 0), 2)
    old_components = _alert_sl_components(alert, contract)
    current_effective = old_components["effective_sl"]
    price_info = _resolve_fresh_trade_price(contract, alert)
    _log(
        f"[MobileTradeControlRequest] request_id={request_id} type=RAISE_SL trade_id={trade_id} "
        f"contract={contract} requested_value={requested_sl:.2f} requested_at={request_payload.get('requested_at') or datetime.now().isoformat(timespec='seconds')}"
    )
    if requested_sl <= current_effective:
        return "REJECTED", "CANNOT_LOWER_SL", _control_ack_fields(
            request_payload=request_payload,
            requested_value=requested_sl,
            applied_value="REJECTED",
            effective_value=current_effective,
            result="REJECTED",
            error="CANNOT_LOWER_SL",
            extra={"contract": contract, "trade_id": trade_id, "alert_id": alert_id},
        )
    if not price_info.get("is_fresh"):
        return "REJECTED", "PRICE_STALE_CANNOT_VALIDATE_SL", _control_ack_fields(
            request_payload=request_payload,
            requested_value=requested_sl,
            applied_value="REJECTED",
            effective_value=current_effective,
            result="REJECTED",
            error="PRICE_STALE_CANNOT_VALIDATE_SL",
            extra={
                "contract": contract,
                "trade_id": trade_id,
                "alert_id": alert_id,
                "price_source": price_info.get("source"),
                "price_age_sec": price_info.get("age_sec"),
            },
        )
    if requested_sl >= _safe_float(price_info.get("price", 0)):
        return "REJECTED", "REQUESTED_SL_ABOVE_OR_EQUAL_PRICE", _control_ack_fields(
            request_payload=request_payload,
            requested_value=requested_sl,
            applied_value="REJECTED",
            effective_value=current_effective,
            result="REJECTED",
            error="REQUESTED_SL_ABOVE_OR_EQUAL_PRICE",
            extra={
                "contract": contract,
                "trade_id": trade_id,
                "alert_id": alert_id,
                "price_source": price_info.get("source"),
                "price_age_sec": price_info.get("age_sec"),
            },
        )

    components = _apply_effective_sl_state(alert, contract, source="MOBILE", manual_sl=requested_sl)
    alert["Action Notes"] = (
        f"Manual SL persisted by mobile → requested ₹{requested_sl:.2f} | "
        f"effective ₹{components['effective_sl']:.2f}"
    )
    _persist_open_alert_state(contract, alert)
    _log(
        f"[ManualSLChange] trade_id={trade_id} old_manual_sl={old_components['manual_sl']:.2f} "
        f"new_manual_sl={components['manual_sl']:.2f} old_effective_sl={old_components['effective_sl']:.2f} "
        f"new_effective_sl={components['effective_sl']:.2f} source=MOBILE"
    )
    return "SUCCESS", f"Manual SL recorded at ₹{components['manual_sl']:.2f}", _control_ack_fields(
        request_payload=request_payload,
        requested_value=requested_sl,
        applied_value=components["manual_sl"],
        effective_value=components["effective_sl"],
        result="SUCCESS",
        extra={
            "contract": contract,
            "trade_id": trade_id,
            "alert_id": alert_id,
            "price_source": price_info.get("source"),
            "price_age_sec": price_info.get("age_sec"),
            "original_sl": components["original_hard_sl"],
            "guardian_sl": components["guardian_dynamic_sl"],
            "manual_sl": components["manual_sl"],
            "authority_protection_sl": components["authority_protection_sl"],
        },
    )


def _process_mobile_control_requests() -> None:
    requests = claim_pending_control_requests(source="DESKTOP")
    for request in requests:
        request_id = str(request.get("request_id", "") or "")
        request_type = str(request.get("request_type", "") or "").upper()
        request_payload = dict(request.get("request_payload", {}) or {})
        request_payload.setdefault("request_type", request_type)
        _log(f"[MobileControl] claimed request_id={request_id} request_type={request_type}")
        try:
            if request_type in NOT_WIRED_MOBILE_CONTROLS:
                update_control_request(request_id, "NOT_WIRED", NOT_WIRED_MOBILE_CONTROLS[request_type])
                _log(f"[MobileControl] completed request_id={request_id} request_type={request_type} status=NOT_WIRED")
            elif request_type in {"RECOVER_FEED", "RECOVER_ACTIVE_TRADING"}:
                symbol_name = str(request_payload.get("symbol") or st.session_state.get("_selected_asset") or "NIFTY 50")
                timeframe_key = str(request_payload.get("timeframe_key") or st.session_state.get("_selected_timeframe") or "5m")
                ok, msg = _run_sync_feed_action(symbol_name, timeframe_key, source="mobile")
                final_status = "SUCCESS" if ok else "FAILED"
                update_control_request(
                    request_id,
                    final_status,
                    msg,
                    extra={
                        "symbol": symbol_name,
                        "timeframe_key": timeframe_key,
                    },
                )
                _log(
                    f"[MobileControl] completed request_id={request_id} request_type={request_type} "
                    f"status={final_status} symbol={symbol_name} timeframe={timeframe_key}"
                )
            elif request_type == "PAUSE_ALERTS":
                set_manual_alert_pause(True, source="mobile")
                update_control_request(request_id, "SUCCESS", "New alert registration paused.")
                _log(f"[MobileControl] completed request_id={request_id} request_type={request_type} status=SUCCESS")
            elif request_type == "RESUME_ALERTS":
                set_manual_alert_pause(False, source="mobile")
                update_control_request(request_id, "SUCCESS", "New alert registration resumed.")
                _log(f"[MobileControl] completed request_id={request_id} request_type={request_type} status=SUCCESS")
            elif request_type == "BROKER_RECONNECT":
                _broker_result = api_helper.force_reconnect(source="mobile", operation="BROKER_RECONNECT")
                _broker_ok = _broker_result.get("action") in ("preserved", "reauthenticated")
                update_control_request(
                    request_id,
                    "SUCCESS" if _broker_ok else "FAILED",
                    str(_broker_result.get("message") or "Authentication check inconclusive; existing session preserved."),
                )
                _log(f"[MobileControl] completed request_id={request_id} request_type={request_type} status=SUCCESS")
            elif request_type == "WEBSOCKET_RESTART":
                if hasattr(api_helper, "LIVE_FEED"):
                    api_helper.LIVE_FEED.stop()
                    time.sleep(0.5)
                ok = api_helper.start_websocket_for_symbols(_mobile_current_ws_symbols())
                final_status = "SUCCESS" if ok else "FAILED"
                update_control_request(
                    request_id,
                    final_status,
                    "WebSocket restarted with current watch symbols." if ok else "WebSocket restart did not confirm a live subscription.",
                )
                _log(f"[MobileControl] completed request_id={request_id} request_type={request_type} status={final_status}")
            elif request_type == "REFRESH_MOBILE_STATUS":
                update_control_request(request_id, "SUCCESS", "Desktop queued a fresh mobile snapshot.")
                _log(f"[MobileControl] completed request_id={request_id} request_type={request_type} status=SUCCESS")
            elif request_type == "EXIT_TRADE":
                final_status, msg, extra = _request_manual_exit(request_payload, request_id)
                update_control_request(request_id, final_status, msg, extra=extra)
                _log(
                    f"[MobileTradeControlApplied] request_id={request_id} type={request_type} "
                    f"applied={extra.get('applied_value')} effective={extra.get('effective_value')} "
                    f"ack={extra.get('ack')} result={final_status} error={extra.get('error', '')}"
                )
            elif request_type == "RAISE_SL":
                final_status, msg, extra = _request_manual_sl_raise(request_payload, request_id)
                update_control_request(request_id, final_status, msg, extra=extra)
                _log(
                    f"[MobileTradeControlApplied] request_id={request_id} type={request_type} "
                    f"applied={extra.get('applied_value')} effective={extra.get('effective_value')} "
                    f"ack={extra.get('ack')} result={final_status} error={extra.get('error', '')}"
                )
            else:
                update_control_request(request_id, "FAILED", f"Unsupported mobile control request: {request_type}")
                _log(f"[MobileControl] completed request_id={request_id} request_type={request_type} status=FAILED")
        except Exception as exc:
            update_control_request(request_id, "FAILED", f"{type(exc).__name__}: {exc}")
            _log(
                f"[MobileControl] completed request_id={request_id} request_type={request_type} "
                f"status=FAILED error={type(exc).__name__}: {exc}"
            )


def _publish_mobile_status() -> None:
    version_meta = load_version_metadata()
    runtime_state = load_runtime_state()
    connection = api_helper.get_connection_health_snapshot() if hasattr(api_helper, "get_connection_health_snapshot") else api_helper.get_connection_status()
    session_health = api_helper.get_broker_session_health() if hasattr(api_helper, "get_broker_session_health") else {}
    session_valid = bool(api_helper.session_is_valid(session_health)) if hasattr(api_helper, "session_is_valid") else str(connection.get("state", "")).lower() == "connected"
    cache = _MC.get_all() if _MC else {}
    cache_diag = _MC.get_diagnostics() if _MC else {}
    strategy = _mobile_strategy_summary()
    guardian = _mobile_guardian_summary()
    active_alerts = _mobile_active_alerts()
    pnl = _mobile_pnl_summary(active_alerts)
    pnl.update(_authority_equity_session(pnl))
    try:
        _gm_authority = st.session_state.get("guardian_manager") or (get_or_create_manager() if GUARDIAN_AVAILABLE else None)
    except Exception:
        _gm_authority = None
    pending_requests = [item for item in list_control_requests() if str(item.get("status", "")).upper() == "PENDING"]
    recent_requests = list(reversed(list_control_requests()[-10:]))

    cache_age = cache_diag.get("cache_age_seconds")
    spot_source = str(cache.get("spot_source", "UNKNOWN") or "UNKNOWN").upper()
    ce_source = str(cache.get("ce_src", "UNKNOWN") or "UNKNOWN").upper()
    pe_source = str(cache.get("pe_src", "UNKNOWN") or "UNKNOWN").upper()
    spot_age_seconds = _mobile_float(cache.get("spot_age_secs"), default=None)
    ce_age_seconds = None
    pe_age_seconds = None
    try:
        if hasattr(api_helper, "LIVE_FEED"):
            ce_symbol = str(cache.get("ce_target", "") or "")
            pe_symbol = str(cache.get("pe_target", "") or "")
            if ce_symbol:
                ce_age_seconds = float(api_helper.LIVE_FEED.get_price_age(ce_symbol))
            if pe_symbol:
                pe_age_seconds = float(api_helper.LIVE_FEED.get_price_age(pe_symbol))
    except Exception:
        pass
    ws_running = bool(getattr(api_helper.LIVE_FEED, "is_running", lambda: False)()) if hasattr(api_helper, "LIVE_FEED") else False
    if not ws_running:
        websocket_status = "DISCONNECTED"
    elif cache_age is not None and cache_age <= 5 and any(src == "WS" for src in (spot_source, ce_source, pe_source)):
        websocket_status = "LIVE"
    elif cache_age is not None and cache_age <= 20:
        websocket_status = "STALE"
    else:
        websocket_status = "UNKNOWN"

    if cache_age is not None and cache_age <= 5 and _mobile_float(cache.get("spot_price")) > 0:
        market_data_status = "HEALTHY"
    elif cache_age is not None and cache_age <= 30 and _mobile_float(cache.get("spot_price")) > 0:
        market_data_status = "DEGRADED"
    elif cache_age is not None and _mobile_float(cache.get("spot_price")) > 0:
        market_data_status = "STALE"
    else:
        market_data_status = "MISSING"

    rest_state = str(connection.get("rest_state", "IDLE") or "IDLE").upper()
    history_state = str(connection.get("history_state", "IDLE") or "IDLE").upper()
    startup_phase = str(connection.get("startup_phase", "IDLE") or "IDLE").upper()
    circuit_open = bool(connection.get("rest_circuit_open")) if "rest_circuit_open" in connection else (bool(api_helper._CIRCUIT.is_open()) if hasattr(api_helper, "_CIRCUIT") else False)
    if getattr(api_helper._CIRCUIT, "is_network_offline", False):
        breaker_status = "OPEN"
    elif circuit_open:
        breaker_status = "OPEN"
    else:
        breaker_status = "CLOSED"

    authority = {}
    authority_trade_states = {}
    if _gm_authority is not None and hasattr(_gm_authority, "evaluate_global_authority"):
        try:
            if hasattr(_gm_authority, "get_all_runtime_states"):
                authority_trade_states = _gm_authority.get_all_runtime_states() or {}
            authority = _gm_authority.evaluate_global_authority(
                active_alerts=active_alerts,
                pnl_summary=pnl,
                system_snapshot={
                    "broker_status": "CONNECTED" if session_valid else str(connection.get("state", "unknown") or "unknown").upper(),
                    "websocket_status": websocket_status,
                    "market_data_status": market_data_status,
                    "candle_status": strategy.get("status", market_data_status),
                    "strategy_engine_age": strategy.get("cycle_age_seconds"),
                    "circuit_breaker_state": breaker_status,
                    "recovery_state": history_state if history_state != "IDLE" else ("STARTING" if startup_phase not in {"READY", "IDLE"} else "NORMAL"),
                    "db_health": "OK" if DB_PATH.exists() else "MISSING",
                    "last_tick_age": cache_age,
                    "required_symbol_freshness": 5,
                    "session_valid": session_valid,
                    "auth_valid": session_valid,
                    "rest_state": rest_state,
                    "rest_rate_limited": rest_state == "RATE_LIMITED",
                    "websocket_connected": websocket_status in {"LIVE", "STALE"},
                    "websocket_fresh": websocket_status == "LIVE",
                    "history_state": history_state,
                    "startup_in_progress": bool(connection.get("startup_in_progress")),
                    "startup_phase": startup_phase,
                },
            )
            st.session_state["_global_authority_state"] = authority.get("state", GlobalAuthorityState.NORMAL.value)
            st.session_state["_global_authority_machine_context"] = dict(authority.get("machine_context") or {})
            _authority_decision = authority.get("decision") or {}
            _authority_log_key = (
                authority.get("mode"),
                authority.get("state"),
                _authority_decision.get("entry_gate"),
                _authority_decision.get("entry_gate_reason"),
                session_valid,
                rest_state,
                websocket_status,
                history_state,
                startup_phase,
            )
            _authority_log_prev = st.session_state.get("_authority_log_key")
            _authority_log_ts = float(st.session_state.get("_authority_log_ts", 0.0) or 0.0)
            _authority_log_now = time.time()
            if _authority_log_key != _authority_log_prev or (_authority_log_now - _authority_log_ts) >= 60.0:
                st.session_state["_authority_log_key"] = _authority_log_key
                st.session_state["_authority_log_ts"] = _authority_log_now
                _DASHBOARD_LOGGER.info(
                    "[GlobalAuthorityDecision] mode=%s prev=%s state=%s transition=%s portfolio_risk=%s system_risk=%s entry_gate=%s reason=%s auth_valid=%s rest_state=%s websocket_fresh=%s history_state=%s startup_phase=%s",
                    authority.get("mode"),
                    _authority_decision.get("previous_state"),
                    authority.get("state"),
                    _authority_decision.get("transition"),
                    _authority_decision.get("portfolio_risk_score"),
                    _authority_decision.get("system_risk_score"),
                    _authority_decision.get("entry_gate"),
                    _authority_decision.get("entry_gate_reason"),
                    session_valid,
                    rest_state,
                    websocket_status == "LIVE",
                    history_state,
                    startup_phase,
                )
            st.session_state["_latest_authority_snapshot"] = authority
            active_contracts = {str(item.get("contract", "")) for item in active_alerts if item.get("contract")}
            authority_trade_states = {
                contract: state
                for contract, state in (authority_trade_states or {}).items()
                if contract in active_contracts
            }
            st.session_state["_authority_trade_states"] = authority_trade_states
            update_authority_runtime_state(
                global_mode=authority.get("mode", st.session_state.get("_global_authority_mode", GlobalAuthorityMode.SELECTIVE.value)),
                global_state=authority.get("state", st.session_state.get("_global_authority_state", GlobalAuthorityState.NORMAL.value)),
                shadow_mode=bool(authority.get("shadow_mode", st.session_state.get("_global_authority_shadow_mode", False))),
                global_state_context=authority.get("machine_context", st.session_state.get("_global_authority_machine_context", {})),
                latest_snapshot=authority,
                daily_equity_session_date=pnl.get("daily_equity_session_date"),
                daily_start_equity=pnl.get("daily_start_equity"),
                daily_peak_equity=pnl.get("daily_peak_equity"),
                individual_overrides=st.session_state.get("_authority_trade_overrides", {}),
                trade_states=authority_trade_states,
            )
        except Exception as exc:
            authority = {
                "mode": st.session_state.get("_global_authority_mode", GlobalAuthorityMode.SELECTIVE.value),
                "state": "ERROR",
                "shadow_mode": bool(st.session_state.get("_global_authority_shadow_mode", True)),
                "error": f"{type(exc).__name__}: {exc}",
            }

    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "desktop": {
            "application_version": version_meta.get("Application Version", "V96d"),
            "strategy_engine_version": version_meta.get("Strategy Engine Version", "2C.1"),
            "desktop_build_version": version_meta.get("Desktop Build Version", "1.0.0"),
            "build_date": version_meta.get("Build Date", ""),
            "build_info": runtime_state.get("build_info", {}),
            "runtime_state": runtime_state,
        },
        "live": {
            "spot_price": _mobile_float(cache.get("spot_price")),
            "spot_source": spot_source,
            "atm_strike": cache.get("atm", 0),
            "expiry": str(cache.get("expiry", "") or ""),
            "ce_symbol": str(cache.get("ce_target", "") or ""),
            "ce_ltp": _mobile_float(cache.get("ce_ltp")),
            "ce_source": ce_source,
            "pe_symbol": str(cache.get("pe_target", "") or ""),
            "pe_ltp": _mobile_float(cache.get("pe_ltp")),
            "pe_source": pe_source,
            "market_open": bool(cache.get("market_open", False)),
            "market_phase": "OPEN" if bool(cache.get("market_open", False)) else "CLOSED",
            "last_market_update": _mobile_iso(cache.get("last_update")),
            "cache_age_seconds": cache_age,
            "refresh_latency_ms": cache_diag.get("refresh_latency_ms"),
            "spot_age_seconds": spot_age_seconds,
            "ce_age_seconds": ce_age_seconds,
            "pe_age_seconds": pe_age_seconds,
        },
        "status": {
            "broker": str(connection.get("state", "unknown") or "unknown").upper(),
            "broker_message": str(connection.get("message", "") or ""),
            "websocket": websocket_status,
            "market_data": market_data_status,
            "circuit_breaker": breaker_status,
            "strategy_engine": f"{strategy['healthy']}/{strategy['total']} HEALTHY" if strategy["total"] else "UNKNOWN",
            "guardian": guardian.get("status", "UNKNOWN"),
            "alerts_paused": alerts_paused(),
            "manual_alert_pause": manual_alert_pause_enabled(),
            "active_alert_count": len(active_alerts),
        },
        "strategy": strategy,
        "guardian": guardian,
        "authority": authority,
        "alerts": {
            "active_count": len(active_alerts),
            "active": active_alerts,
        },
        "pnl": pnl,
        "system_health": {
            "connection": {
                "state": str(connection.get("state", "unknown") or "unknown").upper(),
                "message": str(connection.get("message", "") or ""),
                "last_attempt": connection.get("last_attempt"),
                "login_time": connection.get("login_time"),
                "credential_mode": connection.get("credential_mode"),
                "packages_ok": bool(connection.get("packages_ok")),
            },
            "market_cache": {
                "running": bool(_MC and _MC.is_running),
                "cache_age_seconds": cache_age,
                "refresh_latency_ms": cache_diag.get("refresh_latency_ms"),
                "refresh_count": cache_diag.get("refresh_count"),
                "spot_source": spot_source,
                "ce_source": ce_source,
                "pe_source": pe_source,
            },
            "runtime": {
                "last_clean_shutdown": bool(runtime_state.get("last_clean_shutdown", True)),
                "last_start_time": runtime_state.get("last_start_time"),
                "last_shutdown_time": runtime_state.get("last_shutdown_time"),
            },
            "circuit_breaker": {
                "status": breaker_status,
                "network_offline": bool(getattr(api_helper._CIRCUIT, "is_network_offline", False)) if hasattr(api_helper, "_CIRCUIT") else False,
            },
            "errors": {
                "recent_error_count": len(st.session_state.get("_recent_errors", [])) if isinstance(st.session_state.get("_recent_errors"), list) else 0,
            },
            "active_trade_recovery": dict((get_authority_runtime_state().get("active_trade_recovery", {}) or {})),
        },
        "controls": {
            "supported": list(SUPPORTED_MOBILE_CONTROLS),
            "not_wired": dict(NOT_WIRED_MOBILE_CONTROLS),
            "pending_count": len(pending_requests),
            "recent_requests": recent_requests,
            "authority_mode_control": dict((get_authority_runtime_state().get("mode_control", {}) or {})),
        },
    }
    save_mobile_status(payload)

# ── _safe_rerun — defined EARLY so all module-level call sites can use it ─────
# MUST appear before any `with tab:` blocks that call it.
# Previously defined at the bottom of the file → NameError when buttons in
# tabs (e.g. "Fetch Historical Data") were clicked before the definition
# was reached during the top-to-bottom script execution.
_LAST_RERUN_TS = [0.0]   # legacy fallback; session_state is authoritative

def _in_fragment_rerun_context() -> bool:
    """Return True only while Streamlit is executing a fragment rerun."""
    try:
        _ctx = get_script_run_ctx(suppress_warning=True)
        return bool(getattr(_ctx, "fragment_ids_this_run", None)) if _ctx else False
    except Exception:
        return False

def _safe_rerun(min_gap: float = 1.8, channel: str = "global"):
    """
    Schedule a Streamlit rerun only if ≥min_gap seconds have elapsed since
    the last one. Silently absorbs WebSocket/ASGI closure errors.
    Defined early so all module-level `with tab:` blocks can safely call it.
    """
    import time as _t
    _now = _t.time()
    _last_gate_ts = 0.0
    _gate_key = f"_last_safe_rerun_gate_ts__{channel}"
    try:
        st.session_state["_last_safe_rerun_request_ts"] = _now
        st.session_state["_last_safe_rerun_min_gap"] = float(min_gap)
        st.session_state["_last_safe_rerun_channel"] = channel
        _last_gate_ts = float(st.session_state.get(_gate_key, 0.0) or 0.0)
    except Exception:
        _last_gate_ts = float(_LAST_RERUN_TS[0] or 0.0)
    if _in_fragment_rerun_context() and channel != "engine_heartbeat":
        try:
            st.session_state["_last_safe_rerun_skip_ts"] = _now
            st.session_state["_last_safe_rerun_skip_reason"] = (
                f"blocked in fragment context ({channel})"
            )
        except Exception:
            pass
        return
    if _now - _last_gate_ts < min_gap:
        try:
            st.session_state["_last_safe_rerun_skip_ts"] = _now
            st.session_state["_last_safe_rerun_skip_reason"] = (
                f"rate-limited ({_now - _last_gate_ts:.2f}s < {float(min_gap):.2f}s)"
            )
        except Exception:
            pass
        return   # Too soon — skip; background threads keep data fresh
    _LAST_RERUN_TS[0] = _now
    try:
        st.session_state["_last_safe_rerun_gate_ts"] = _now
        st.session_state[_gate_key] = _now
        st.session_state["_last_safe_rerun_fire_ts"] = _now
        st.session_state["_last_safe_rerun_skip_reason"] = ""
    except Exception:
        pass
    try:
        st.rerun()   # ← calls st.rerun(), NOT itself (was recursive before fix)
    except Exception as _re:
        # v79 FIX — root cause of the recurring
        # "Unexpected ASGI message 'websocket.send', after sending
        # 'websocket.close'" error in the logs.
        #
        # st.rerun() does not raise a normal error to react to — it raises
        # Streamlit's OWN internal control-flow exception (RerunException),
        # which Streamlit's runtime relies on propagating all the way up to
        # actually stop this script run and start the next one. The keyword
        # list below (\"closed\", \"loop\", \"runtime\", ...) was broad enough
        # that it could match the rerun exception itself — e.g. its class
        # path / repr contains \"runtime\" — and silently swallow it. When
        # that happens, the script does NOT stop here as it's supposed to;
        # it keeps running, reaches the unconditional rerun loop at the very
        # bottom of the file, and calls st.rerun() a SECOND time in the same
        # pass — on a connection whose close sequence the first (swallowed)
        # call may have already started. That second call is what Uvicorn
        # rejects with the ASGI error you see in the logs.
        #
        # Fix: explicitly detect and re-raise Streamlit's actual rerun/stop
        # control exceptions first (by class name, version-tolerant — these
        # must NEVER be caught by application code), and only THEN apply the
        # broad keyword suppression for genuinely cosmetic, separate ASGI/
        # connection errors that occur outside st.rerun()'s own control flow.
        _re_cls = type(_re).__name__
        if _re_cls in ("RerunException", "StopException", "ScriptControlException"):
            raise
        _s = str(_re).lower()
        # Absorb all shutdown / event-loop / WebSocket closure errors.
        # These happen when Streamlit is closing and the event loop is torn down.
        # RuntimeError("Event loop is closed") and ConnectionResetError are both
        # cosmetic — the app has already exited when they appear.
        if not any(k in _s for k in ["closed", "loop", "asgi", "websocket",
                                      "send", "starlette", "runtime"]):
            raise

# ── Module-level logger ──────────────────────────────────────────────────────
# Mirrors the _log in api_helper, trade_guardian, market_cache.
# Writes to same daily log file so all modules share one timeline.
def _log(msg: str) -> None:
    safe_msg = unicodedata.normalize("NFKD", msg).encode("ascii", "ignore").decode("ascii")
    _DASHBOARD_LOGGER.info(safe_msg or msg.encode("ascii", "backslashreplace").decode("ascii"))


# ── Exception Ring Buffer ─────────────────────────────────────────────────────
# Replaces "except Exception: pass" in critical paths.
# Stores the last 50 errors for the Exception Dashboard.
# Thread-safe. Never raises — logging must NEVER crash the trading engine.
import collections as _collections
import traceback as _traceback

_ERR_RING: _collections.deque = _collections.deque(maxlen=50)
_FEATURE_AUDIT: _collections.deque = _collections.deque(maxlen=250)
_FRAGMENT_AUDIT_STATE: dict = {
    "last_queue_ts": "",
    "last_promote_ts": "",
    "last_consume_ts": "",
    "last_result_ts": "",
    "last_contract": "",
    "last_strategy": "",
    "last_action": "",
    "last_status": "idle",
    "last_reason": "",
    "last_detail": "",
}

def _log_exc(source: str, exc: Exception, extra: str = "") -> None:
    """
    Record an exception in the ring buffer AND write to the file log.
    Replaces `except Exception: pass` in all critical paths.
    Usage: except Exception as e: _log_exc("Guardian.start", e, f"contract={contract}")
    """
    import time as _t
    try:
        _entry = {
            "ts":      __import__("datetime").datetime.now().strftime("%H:%M:%S"),
            "source":  source,
            "type":    type(exc).__name__,
            "msg":     str(exc)[:200],
            "extra":   extra[:100] if extra else "",
            "tb":      _traceback.format_exc()[-400:],
        }
        _ERR_RING.append(_entry)
        _log(f"[{source}] {type(exc).__name__}: {exc}" + (f" | {extra}" if extra else ""))
    except Exception:
        pass   # Ring buffer itself must never crash

def _feature_log(feature: str, status: str, detail: str, contract: str = "", strategy: str = "") -> None:
    """Structured live feature log for sidebar debugging and post-mortem tracing."""
    try:
        ts = datetime.now().strftime("%H:%M:%S")
        entry = {
            "ts": ts,
            "feature": feature,
            "status": status,
            "contract": contract,
            "strategy": strategy,
            "detail": detail[:220],
        }
        _FEATURE_AUDIT.append(entry)
        _log(
            f"[Feature:{feature}] {status}"
            + (f" | {contract}" if contract else "")
            + (f" | {strategy}" if strategy else "")
            + (f" | {detail}" if detail else "")
        )
    except Exception:
        pass

# ─────────────────────────────────────────────────────────────────────────────
# PAGE CONFIG
# ─────────────────────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="HFT Pro Terminal",
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ── Suppress Ctrl+C "Clear Caches" popup ────────────────────────────────────
# Streamlit ≥1.28 binds the C key (and Ctrl+C when nothing is selected) to its
# internal "Clear cache" developer shortcut. This causes the popup to appear
# whenever a trader presses Ctrl+C as a reflex action (e.g. terminal habit).
# Fix: inject JS into the parent document in the capture phase so the event
# is consumed before Streamlit's listener sees it.
# st.html() is the modern replacement for st.components.v1.html (deprecated 2026-06-01).
# Scripts in st.html() run in the main document context (no iframe),
# so window.parent is not needed — use document directly.
try:
    st.html("""
<script>
(function() {
    document.addEventListener('keydown', function(e) {
        var isCopy = (e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key === 'c';
        if (isCopy) {
            var sel = window.getSelection ? window.getSelection().toString() : '';
            if (!sel || sel.length === 0) {
                e.stopImmediatePropagation();
                e.stopPropagation();
            }
        }
    }, true);
})();
</script>
""")
except Exception:
    pass   # st.html not available in this Streamlit version

try:
    st.html("""
<script>
(function() {
    const TOGGLE_SELECTORS = [
        'button[data-testid="collapsedControl"]',
        'button[data-testid="stSidebarCollapsedControl"]',
        'div[data-testid="collapsedControl"] > button',
        'div[data-testid="stSidebarCollapsedControl"] > button'
    ];

    function findToggleButton() {
        for (const selector of TOGGLE_SELECTORS) {
            const toggle = document.querySelector(selector);
            if (toggle) return toggle;
        }
        return null;
    }

    function ensureSidebarOpen() {
        const sidebar = document.querySelector('section[data-testid="stSidebar"]');
        if (!sidebar) return;
        const expanded = sidebar.getAttribute('aria-expanded');
        const width = sidebar.getBoundingClientRect().width;
        if (expanded === 'false' || (width > 0 && width < 120)) {
            const toggle = findToggleButton();
            if (toggle) toggle.click();
        }
    }

    ensureSidebarOpen();
    new MutationObserver(ensureSidebarOpen).observe(document.body, { childList: true, subtree: true, attributes: true });
    window.addEventListener('resize', ensureSidebarOpen);
})();
</script>
""")
except Exception:
    pass

# ─────────────────────────────────────────────────────────────────────────────
# CSS
# ─────────────────────────────────────────────────────────────────────────────
st.markdown("""
<style>
    @import url('https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;600;700&family=Syne:wght@600;700;800&display=swap');

    html, body, [class*="css"] { font-family: 'JetBrains Mono', monospace; font-size:13px; }
    header[data-testid="stHeader"] {
        display:flex!important;
        visibility:visible!important;
        opacity:1!important;
        background:rgba(8,11,16,0.82)!important;
        backdrop-filter:blur(8px)!important;
        z-index:1000000!important;
    }
    div[data-testid="stToolbar"] { display:none!important; }
    div[data-testid="stDecoration"] { display:none!important; }
    [data-testid="collapsedControl"],
    [data-testid="stSidebarCollapsedControl"],
    button[data-testid="collapsedControl"],
    button[data-testid="stSidebarCollapsedControl"],
    div[data-testid="collapsedControl"] > button,
    div[data-testid="stSidebarCollapsedControl"] > button {
        display:none!important;
        visibility:hidden!important;
        opacity:0!important;
        pointer-events:none!important;
    }
    [data-testid="stAppViewContainer"] { background-color:#080b10; }
    .block-container, div[data-testid="stMainBlockContainer"] {
        max-width:none!important;
        padding-top:0.08rem!important;
        padding-bottom:0!important;
        padding-left:0.35rem!important;
        padding-right:0.35rem!important;
        background-color:#080b10;
    }
    section[data-testid="stSidebar"] { background-color:#0d1117; border-right:1px solid #21262d; }
    section[data-testid="stSidebar"] > div:first-child {
        padding-top:0.25rem!important;
    }
    section[data-testid="stSidebar"][aria-expanded="false"] {
        min-width:21rem!important;
        max-width:21rem!important;
        width:21rem!important;
        overflow:visible!important;
        transform:none!important;
        margin-left:0!important;
        border-right:1px solid #21262d!important;
    }
    section[data-testid="stSidebar"][aria-expanded="false"] > div {
        min-width:21rem!important;
        max-width:21rem!important;
        width:21rem!important;
        overflow:visible!important;
        transform:none!important;
    }
    .element-container { margin-bottom:0.15rem!important; }

    div[data-testid="metric-container"] {
        background:linear-gradient(135deg,#161b22 0%,#0d1117 100%);
        padding:4px 8px; border-radius:6px; border:1px solid #21262d;
    }
    div[data-testid="stMetricLabel"] > label { font-size:0.52rem!important; color:#6e7681!important; text-transform:uppercase; letter-spacing:0.08em; }
    div[data-testid="stMetricValue"] > div   { font-size:0.74rem!important; font-family:'JetBrains Mono',monospace!important; font-weight:700; color:#e6edf3; }
    div[data-testid="stMetricDelta"] > div   { font-size:0.58rem!important; }

    .conn-box { padding:6px 10px; border-radius:6px; font-size:0.72rem; font-family:'JetBrains Mono',monospace; margin-bottom:4px; }
    .conn-ok   { background:rgba(16,185,129,0.12); border:1px solid #10b981; color:#34d399; }
    .conn-fail { background:rgba(239,68,68,0.12);  border:1px solid #ef4444; color:#f87171; }
    .conn-wait { background:rgba(245,158,11,0.10); border:1px solid #f59e0b; color:#fbbf24; }

    .log-line  { font-size:0.68rem; font-family:'JetBrains Mono',monospace; padding:1px 0; color:#8b949e; }
    .log-ok    { color:#34d399; } .log-err { color:#f87171; } .log-warn { color:#fbbf24; }

    .strat-card { padding:4px 8px; border-radius:5px; text-align:center; margin-bottom:3px; font-size:0.72rem; font-weight:700; border:1px solid rgba(255,255,255,0.05); font-family:'JetBrains Mono',monospace; }
    .strat-scan { background:rgba(245,158,11,0.08); color:#fbbf24; border-left:3px solid #f59e0b; }
    .strat-buy  { background:rgba(16,185,129,0.12); color:#34d399; border-left:3px solid #10b981; }
    .strat-sell { background:rgba(239,68,68,0.12);  color:#f87171; border-left:3px solid #ef4444; }

    .premium-box { background:#0d1117; border:1px solid #21262d; border-radius:6px; padding:8px; margin-top:4px; }
    .mi-card { background:#0d1117; border:1px solid #21262d; border-radius:6px; padding:8px 10px; margin-bottom:4px; }
    .factor-pass { color:#34d399; } .factor-fail { color:#f87171; }
    .score-bar-bg { background:#21262d; border-radius:4px; height:6px; }
    .score-bar-fill { border-radius:4px; height:6px; }

    h2,h3 { color:#e6edf3; font-family:'Syne',sans-serif!important; font-size:0.95rem!important; margin-bottom:2px!important; }
    h4    { color:#8b949e; font-size:0.78rem!important; margin-bottom:2px!important; }
    p     { font-size:0.72rem!important; margin-bottom:3px!important; color:#c9d1d9; }

    .stButton>button { background:#21262d; border:1px solid #30363d; color:#e6edf3; font-family:'JetBrains Mono',monospace; font-size:0.72rem; border-radius:5px; padding:3px 10px; }
    .stButton>button:hover { background:#30363d; border-color:#58a6ff; color:#58a6ff; }

    .stTabs [data-baseweb="tab-list"] { background:#0d1117; border-bottom:1px solid #21262d; gap:0; }
    .stTabs [data-baseweb="tab"]      { font-family:'JetBrains Mono',monospace; font-size:0.68rem; color:#6e7681; padding:4px 8px; }
    .stTabs [aria-selected="true"]    { color:#58a6ff; border-bottom:2px solid #58a6ff; background:transparent; }
    .stDataFrame { font-size:0.7rem!important; }
    hr { margin:4px 0!important; border-color:#21262d!important; }
    .stExpander { margin-bottom:3px!important; }
    [data-testid="stExpander"] summary { font-size:0.75rem!important; padding:4px 8px!important; }
</style>
""", unsafe_allow_html=True)


# ─────────────────────────────────────────────────────────────────────────────
# MARKET CLOCK
# ─────────────────────────────────────────────────────────────────────────────

# ── Guardian Analytics ────────────────────────────────────────────────────────
def _render_guardian_analytics():
    """Interactive trade history and Guardian performance analytics. No SQL needed."""
    try:
        import sqlite3, os, datetime as _dt
        _db = api_helper.DB_FILE
        if not os.path.exists(_db):
            st.info("No trade history yet. Analytics appear after first closed trade.")
            return

        conn = sqlite3.connect(_db, timeout=3)

        # ── Summary by exit type ─────────────────────────────────────────────
        _rows = conn.execute("""
            SELECT guardian_action,
                   COUNT(*) as cnt,
                   ROUND(AVG(profit_pct),2)  as avg_pnl,
                   ROUND(SUM(profit_inr),0)  as total_inr,
                   ROUND(AVG(sl_saved_pct),2) as avg_saved,
                   ROUND(SUM(sl_saved_inr),0) as total_saved,
                   ROUND(AVG(health_at_exit),0) as avg_health
            FROM trade_history
            WHERE guardian_action IS NOT NULL
            GROUP BY guardian_action ORDER BY cnt DESC
        """).fetchall()

        if _rows:
            st.markdown("**📋 Performance By Exit Type**")
            import pandas as _pd_ga
            _df_sum = _pd_ga.DataFrame(_rows, columns=[
                "Exit Type","Count","Avg P&L %","Total P&L (₹)",
                "Avg Saved %","Total Saved (₹)","Avg Health"])
            st.dataframe(_df_sum, width='stretch', hide_index=True)

        # ── Overall stats ────────────────────────────────────────────────────
        _stats = conn.execute("""
            SELECT COUNT(*),
                   SUM(CASE WHEN profit_pct > 0 THEN 1 ELSE 0 END),
                   ROUND(AVG(profit_pct),2),
                   ROUND(SUM(profit_inr),0),
                   ROUND(SUM(sl_saved_inr),0),
                   SUM(CASE WHEN guardian_action='GUARDIAN_EXIT' THEN 1 ELSE 0 END),
                   SUM(CASE WHEN guardian_action='PARTIAL_EXIT'  THEN 1 ELSE 0 END)
            FROM trade_history
        """).fetchone()

        if _stats and _stats[0] > 0:
            _mc1, _mc2, _mc3, _mc4 = st.columns(4)
            _win_rate = (_stats[1] / _stats[0] * 100) if _stats[0] else 0
            _mc1.metric("Total Trades",    str(_stats[0]))
            _mc2.metric("Win Rate",        f"{_win_rate:.1f}%")
            _mc3.metric("Total P&L",       f"₹{(_stats[3] or 0):+,.0f}")
            _mc4.metric("Guardian Saved",  f"₹{(_stats[4] or 0):+,.0f}",
                        help="₹ saved by early Guardian exits vs waiting for full SL hit")
            _mc5, _mc6 = st.columns(2)
            _mc5.metric("Guardian Exits",  str(_stats[5] or 0),
                        help="Exits triggered by health/decay/survival analysis")
            _mc6.metric("Partial Exits",   str(_stats[6] or 0),
                        help="Partial profit bookings at Target 1")

        st.divider()

        # ── Full trade history ───────────────────────────────────────────────
        _days_back = st.slider("Show last N days", 1, 90, 7, key="_analytics_days")
        _cutoff    = (datetime.now() - __import__("datetime").timedelta(
                      days=_days_back)).strftime("%Y-%m-%d")
        _all = conn.execute("""
            SELECT trade_date, entry_time, exit_time, contract, strategy,
                   entry_price, exit_price, stop_loss, target,
                   profit_pct, profit_inr, exit_reason, guardian_action,
                   sl_saved_pct, sl_saved_inr, health_at_exit, survival_at_exit,
                   lots, lot_size
            FROM trade_history WHERE trade_date >= ? ORDER BY id DESC LIMIT 200
        """, (_cutoff,)).fetchall()
        conn.close()

        if _all:
            import pandas as _pd_ga2
            _df = _pd_ga2.DataFrame(_all, columns=[
                "Date","Entry","Exit","Contract","Strategy",
                "Entry ₹","Exit ₹","SL ₹","TGT ₹",
                "P&L %","P&L ₹","Exit Reason","Guardian Action",
                "Saved %","Saved ₹","Health","Survival","Lots","LotSz"])
            for _c in ["Entry ₹","Exit ₹","SL ₹","TGT ₹"]:
                _df[_c] = _df[_c].apply(
                    lambda v: f"₹{v:,.2f}" if v and v != 0 else "—")
            for _c in ["P&L %","Saved %"]:
                _df[_c] = _df[_c].apply(
                    lambda v: f"{v:+.2f}%" if v is not None and v != 0 else "—")
            for _c in ["P&L ₹","Saved ₹"]:
                _df[_c] = _df[_c].apply(
                    lambda v: f"₹{v:+,.0f}" if v and v != 0 else "—")
            st.dataframe(_df, width='stretch', hide_index=True, height=350)
            st.caption(
                f"{len(_df)} trade(s) · last {_days_back} day(s) · "
                f"DB: data/trading_data.db")
        else:
            st.info(f"No closed trades in the last {_days_back} day(s).")

    except Exception as _ae:
        st.error(f"Analytics error: {_ae}")


def get_market_status() -> str:
    ist     = timezone(timedelta(hours=5, minutes=30))
    now_ist = datetime.now(ist)
    if now_ist.weekday() >= 5:
        return "🔴 Closed (Weekend)"
    open_t  = now_ist.replace(hour=9,  minute=15, second=0, microsecond=0)
    close_t = now_ist.replace(hour=15, minute=30, second=0, microsecond=0)
    if open_t <= now_ist <= close_t:
        return "🟢 Live"
    return "🔴 Closed"

current_market_status = get_market_status()


# ─────────────────────────────────────────────────────────────────────────────
# SESSION STATE
# ─────────────────────────────────────────────────────────────────────────────
_defaults = {
    "live_alerts":        [],
    "open_live_alerts":   {},
    "top_tickers":        {"NIFTY": "—"},   # v84: NIFTY-only, other indices removed
    "auto_pilot_active":  False,
    "live_price_val":     "—",
    "conn_test_logs":     [],
    "tickers_initialized": False,
    "alerts_initialized": False,
}

# Guardian Manager — ALWAYS use the module-level singleton.
# CRITICAL FIX: st.session_state.guardian_manager and get_or_create_manager()
# must be the SAME instance. Previous bug: start_guardian used singleton but
# Bot Analysis used session_state instance → different objects → status always None.
if GUARDIAN_AVAILABLE:
    try:
        _gm_singleton = get_or_create_manager()   # module-level, survives reruns
        st.session_state.guardian_manager = _gm_singleton   # keep in sync
    except Exception:
        st.session_state.guardian_manager = None
else:
    st.session_state.guardian_manager = None

for k, v in _defaults.items():
    if k not in st.session_state:
        st.session_state[k] = v

_runtime_state = load_runtime_state()
if _runtime_state.get("previous_clean_shutdown", _runtime_state.get("last_clean_shutdown", True)) is False:
    st.sidebar.warning("Previous desktop session ended unexpectedly. Review DB/log health before resuming live trading.")

_authority_runtime = get_authority_runtime_state()
if "_global_authority_mode" not in st.session_state:
    st.session_state["_global_authority_mode"] = normalize_global_mode(
        _authority_runtime.get("global_mode", GlobalAuthorityMode.SELECTIVE.value)
    )
if "_global_authority_state" not in st.session_state:
    st.session_state["_global_authority_state"] = str(
        _authority_runtime.get("global_state", GlobalAuthorityState.NORMAL.value)
    ).upper()
if "_global_authority_shadow_mode" not in st.session_state:
    st.session_state["_global_authority_shadow_mode"] = bool(
        _authority_runtime.get("shadow_mode", False)
    )
if "_global_authority_machine_context" not in st.session_state:
    _saved_machine_context = _authority_runtime.get("global_state_context", {})
    st.session_state["_global_authority_machine_context"] = (
        dict(_saved_machine_context) if isinstance(_saved_machine_context, dict) else {}
    )
if "_authority_trade_overrides" not in st.session_state:
    _saved_overrides = _authority_runtime.get("individual_overrides", {})
    st.session_state["_authority_trade_overrides"] = dict(_saved_overrides) if isinstance(_saved_overrides, dict) else {}
if "_authority_trade_states" not in st.session_state:
    _saved_trade_states = _authority_runtime.get("trade_states", {})
    st.session_state["_authority_trade_states"] = dict(_saved_trade_states) if isinstance(_saved_trade_states, dict) else {}
if "_latest_authority_snapshot" not in st.session_state:
    _saved_snapshot = _authority_runtime.get("latest_snapshot", {})
    st.session_state["_latest_authority_snapshot"] = dict(_saved_snapshot) if isinstance(_saved_snapshot, dict) else {}

# ── New trading day reset ─────────────────────────────────────────────────────
# Per explicit request: "when tool is closed all values used in variables are
# lost — a new day, new variables should be created using live data." Without
# this, if the Streamlit process is simply left running overnight (browser
# closed, process untouched) rather than fully restarted, every cached
# session_state value — cooldown timers, last-seen signals, ATM fragment
# caches, ticker values — would still be sitting there at market open the
# next day, dated from yesterday afternoon. This explicitly detects a
# calendar-date change and wipes everything signal/cache-related so the new
# day starts from a clean slate, regardless of whether the process restarted.
_today_iso = datetime.now().date().isoformat()
if st.session_state.get("_session_trading_date") != _today_iso:
    _is_first_load = "_session_trading_date" not in st.session_state
    st.session_state["_session_trading_date"] = _today_iso
    if not _is_first_load:
        _log(f"[NewDay] Trading date changed — resetting cached signal/cache state for {_today_iso}")
        _stale_keys = [
            "top_tickers", "_trade_cooldown", "_last_atm_signal",
            "_fragment_pending_signal", "_auto_register_signal",
            "_idx_buy_flag", "_idx_sell_flag", "_idx_buy_last_ts", "_idx_sell_last_ts",
            "_live_ce_alert", "_live_pe_alert", "_live_ce_target", "_live_pe_target",
            "_live_ce_src", "_live_pe_src", "_atm_radar_ce", "_atm_radar_pe", "_atm_radar_ts",
            "_idx_signal_text", "_pe_signal_blocked", "_ce_signal_blocked",
            "_premium_ladder", "_ladder_bull_bonus",
        ]
        for _sk in _stale_keys:
            st.session_state.pop(_sk, None)
        st.session_state["top_tickers"] = {"NIFTY": "—"}   # v84: NIFTY-only
        try:
            _TRADE_COOLDOWN.clear()   # module-level cooldown dict (survives reruns) — also stale across days
        except Exception:
            pass
        try:
            api_helper.clear_stale_alerts()   # purge any previous-day open_live_alerts DB rows
        except Exception:
            pass

# ── Rerender counter — incremented every time the main page script runs ───────
st.session_state["_render_count"] = st.session_state.get("_render_count", 0) + 1
import time as _rc_time
st.session_state["_last_render_ts"] = _rc_time.time()

# ── Eager login: trigger API session on first page render ────────────────────
# This runs _SESSION.get() immediately so login completes before any UI renders.
# Without this, the first get_live_price() call blocks the render while logging in.
if "api_session_started" not in st.session_state:
    st.session_state.api_session_started = True
    try:
        api_helper.get_smart_api_session()   # triggers login in background
    except Exception:
        pass

# ── Clear stale (previous-day) alerts on first load of the day ───────────────
if not st.session_state.alerts_initialized:
    st.session_state.alerts_initialized = True
    try:
        api_helper.clear_stale_alerts()
    except Exception:
        pass

    # ── State Recovery Engine ─────────────────────────────────────────────────
    # Load persisted alerts. If the UI restarted (browser refresh, Streamlit
    # rerun, PC sleep), we recover all active alerts and rebuild their guardians.
    # "A professional trading platform must survive: UI crash, browser refresh,
    #  Streamlit restart, PC sleep, network interruption." — reviewer
    recovered = api_helper.load_open_live_alerts(today_only=True)

    # Filter to only genuinely open alerts (not closed/expired from previous run)
    _active_recovered = {
        k: v for k, v in (recovered or {}).items()
        if v.get("Status") not in ("CLOSED", "EXPIRED", "EXIT")
    }

    if _active_recovered:
        # KEY FIX: Mark every recovered alert with _recovered=True.
        #
        # Root cause of 0 alerts after version upgrade:
        # v11 left 4 OPEN alerts in DB → v12 State Recovery loaded them →
        # _register_live_alert guard: "signal unchanged, skip" → 0 new alerts.
        #
        # With _recovered=True, _register_live_alert ALWAYS allows re-registration,
        # refreshing the stale entry with the current market data.
        for _c in _active_recovered:
            _active_recovered[_c]["_recovered"] = True

        st.session_state.open_live_alerts = _active_recovered

        # NOTE: Do NOT pre-load candle cache here. Startup API calls for old
        # contracts can exhaust the rate limit before the live scanner runs.
        # The ATM radar populates the cache on its first scan instead.

        # Rebuild Trade Guardian Bots for every recovered active alert
        if GUARDIAN_AVAILABLE:
            try:
                _gm_rec = get_or_create_manager()
                _rebuilt = 0
                for _contract, _alert in _active_recovered.items():
                    try:
                        _opp_rec = (_contract[:-2]+"PE"
                                    if _contract.upper().endswith("CE")
                                    else _contract[:-2]+"CE")
                        _gm_rec.start_guardian(
                            contract          = _contract,
                            entry_price       = float(_alert.get("Entry") or 0),
                            entry_snapshot    = _alert.get("Entry Snapshot") or {},
                            strategy          = _alert.get("Strategy") or "",
                            # v79 FIX: was hardcoded lots=1, lot_size=75 — ignored the
                            # alert's actual sized position, so Guardian's own exit
                            # execution (e.g. Authority Mode) would place orders for
                            # 1 lot of 75 units regardless of real position size.
                            lots              = int(_alert.get("_lots", 1) or 1),
                            lot_size          = int(_alert.get("_lot_size", api_helper.NIFTY_LOT_SIZE) or api_helper.NIFTY_LOT_SIZE),
                            opposite_contract = _opp_rec,
                            # v84 FIX: was missing entirely — start_guardian()
                            # defaults partial_booking_enabled=False, so every
                            # guardian rebuilt on recovery silently lost partial
                            # booking regardless of the user's sidebar setting.
                            target_price            = _safe_float(_alert.get("Target", 0)),
                            partial_booking_enabled = bool(st.session_state.get("_partial_booking_enabled", True)),
                            partial_booking_pct     = int(st.session_state.get("_partial_booking_pct", 50)),
                            authority_mode     = bool(st.session_state.get("_authority_mode_global", False)),
                            manual_override    = (st.session_state.get("_authority_trade_overrides", {}) or {}).get(_contract),
                            restored_authority_state = _authority_restored_trade_state(_contract),
                        )
                        _rebuilt += 1
                    except Exception:
                        pass
                if _rebuilt > 0:
                    st.session_state.guardian_manager = _gm_rec
            except Exception as _re:
                _log(f"[Recovery] Guardian rebuild failed: {_re}")
    else:
        st.session_state.open_live_alerts = {}

    # ── Orphaned-Guardian Reconciliation ─────────────────────────────────────
    # v85 FIX: root cause of "2 Trade Guardian Bots active" but only 1 alert
    # visible in the table. The ONLY existing path that restores a contract
    # into THIS session's open_live_alerts after a session reset (browser
    # reconnect, WS disconnect, frozen rerun, etc.) lives inside
    # _register_live_alert()'s DB guard — but that only runs when a FRESH
    # signal fires again for that exact contract. If a contract's strategy
    # condition stops being true after the reset (e.g. price moved away from
    # the setup that triggered it), nothing ever calls _register_live_alert()
    # for it again, so it never gets the chance to restore itself — even
    # though its Guardian thread is a process-wide singleton that kept running
    # the whole time, completely unaware the session lost track of it.
    # This runs once per page load: reconcile every ALIVE guardian against
    # this session's open_live_alerts, restoring any that are missing (using
    # the DB as source of truth) instead of waiting for a contract-specific
    # signal that may never come again.
    if GUARDIAN_AVAILABLE:
        try:
            _gm_recon = st.session_state.get("guardian_manager") or get_or_create_manager()
            with _gm_recon._lock:
                _alive_contracts = [c for c, b in _gm_recon._guardians.items() if b.is_alive()]
            for _ac in _alive_contracts:
                if _ac in st.session_state.open_live_alerts:
                    continue
                if api_helper.is_contract_open_today(_ac):
                    _restored_orphan = api_helper.load_open_live_alerts().get(_ac, {})
                    if _restored_orphan:
                        st.session_state.open_live_alerts[_ac] = _restored_orphan
                        _log(f"[Reconcile] Restored orphaned alert {_ac} into session "
                             f"— Guardian was alive but missing from open_live_alerts.")
                    else:
                        _log(f"[Reconcile] {_ac} has an alive Guardian but no DB row — "
                             f"stopping orphaned Guardian.")
                        _gm_recon.stop_guardian(_ac)
                else:
                    _log(f"[Reconcile] {_ac} has an alive Guardian but is not OPEN in DB "
                         f"(already closed) — stopping orphaned Guardian.")
                    _gm_recon.stop_guardian(_ac)
        except Exception as _rec_e:
            _log(f"[Reconcile] Orphan reconciliation failed: {_rec_e}")

    # Load closed trade history from DB (last 7 days) for the Alert Log
    # This makes the Alert Log survive restarts and page refreshes.
    st.session_state.live_alerts = api_helper.load_trade_history(days=7)

    # ── Auto-load Telegram credentials from telegram_config.env at startup ──
    # This populates the UI text fields so the user can see what's configured.
    if not st.session_state.get("_tg_token", ""):
        try:
            from notifications import _load_telegram_config as _ltc
            _auto_tok, _auto_cid = _ltc()
            if _auto_tok:
                st.session_state["_tg_token"]   = _auto_tok
                st.session_state["_tg_chat_id"] = _auto_cid
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────
def _safe_float(v, default=0.0):
    try:
        if v in (None, ""):
            return default
        return float(v)
    except (TypeError, ValueError):
        return default

def _fmt_rupee(v):
    if isinstance(v, (int, float, np.integer, np.floating)):
        return f"₹{v:,.2f}"
    return str(v) if v not in (None, "") else "-"

def _fmt_pct(v):
    if isinstance(v, (int, float, np.integer, np.floating)):
        return f"{v:.1f}%"
    return str(v) if v not in (None, "") else "-"

def _is_live_val(v) -> bool:
    """True if the value is a usable float (not an error string)."""
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False


def _get_live_price_cache_first(symbol: str,
                                max_ws_age: float = 10.0,
                                allow_rest: bool = True):
    """
    Resolve price via cache-first path:
      1) LIVE_FEED fresh tick
      2) MarketCache spot / alert / ATM buckets
      3) REST fallback (optional)
    Returns (price_or_none, source_label).
    """
    resolved = api_helper.resolve_live_price(
        symbol,
        max_ws_age_sec=max_ws_age,
        allow_rest_fallback=allow_rest,
        rest_min_interval_sec=5.0,
        allow_db_stale=True,
    )
    price = resolved.get("price")
    if price is None:
        return None, str(resolved.get("source", "FAIL"))
    return float(price), str(resolved.get("source", "FAIL"))


# ─────────────────────────────────────────────────────────────────────────────
# TICKER BAR — @st.fragment so it updates every 2s WITHOUT rebuilding the page
# ─────────────────────────────────────────────────────────────────────────────
@st.fragment(run_every=2)
def _live_ticker_bar():
    """
    Runs every 2 seconds independently.
    Only this HTML block rerenders — tabs, expanders, Guardian panels stay frozen.
    Reads from market_cache (zero API calls, zero full-page rebuilds).
    """
    try:
        _process_mobile_control_requests()
    except Exception as exc:
        _log(f"[MobileControl] fragment service error: {type(exc).__name__}: {exc}")
    try:
        _publish_mobile_status()
    except Exception as exc:
        _log(f"[MobileStatus] fragment publish error: {type(exc).__name__}: {exc}")

    _idx = (_MC.get("index_prices") or {}) if _MC else {}
    _spot = _MC.get("spot_price", 0) if _MC else 0
    _src  = _MC.get("spot_source", "STALE") if _MC else "STALE"
    _src_col = "#34d399" if _src == "WS" else "#f59e0b" if _src == "REST" else "#f87171"

    # Update session_state tickers from cache (for backward compat with other code)
    if _idx:
        # Guard: initialize top_tickers if the main page crashed before init
        if "top_tickers" not in st.session_state or not isinstance(st.session_state.top_tickers, dict):
            st.session_state["top_tickers"] = {}
        for _k, _ss in [("NIFTY","NIFTY")]:   # v84: NIFTY-only
            _p = _idx.get(_k, 0)
            if _p > 0:
                st.session_state.top_tickers[_k] = f"₹{_p:,.2f}"

    _now_ist = datetime.now(__import__("datetime").timezone(
        __import__("datetime").timedelta(hours=5, minutes=30)))
    _in_mkt = (_now_ist.weekday() < 5 and
               (_now_ist.hour > 9 or (_now_ist.hour == 9 and _now_ist.minute >= 15)) and
               (_now_ist.hour < 15 or (_now_ist.hour == 15 and _now_ist.minute <= 30)))
    current_market_status = " 🟢 Live" if _in_mkt else " ⚫ Closed"

    _tickers_html = "".join([
        f'<div style="display:flex;flex-direction:column;align-items:flex-start;'
        f'padding:1px 8px 1px 0;border-right:1px solid #21262d;margin-right:6px">' +
        f'<span style="font-size:0.58rem;color:#6e7681;font-weight:600;'
        f'text-transform:uppercase;letter-spacing:0.06em">{name}</span>' +
        f'<span style="font-size:0.82rem;font-weight:700;color:#e6edf3;'
        f'font-family:JetBrains Mono,monospace">{val}</span>'
        f'<span style="font-size:0.52rem;color:{_src_col}">{_src}</span></div>'
        for name, val in [
            # v84 FIX: BANK NIFTY / FINNIFTY / SENSEX were never fetched
            # (NIFTY-only fix from a previous round), so these columns always
            # rendered as permanent blank "—" placeholders. Removed entirely
            # rather than just leaving empty UI.
            ("NIFTY 50",   st.session_state.top_tickers.get("NIFTY",    "—")),
        ]
    ])
    st.markdown(
        f'<div style="display:flex;align-items:center;flex-wrap:nowrap;overflow-x:auto;'
        f'padding:1px 0 2px 0;gap:0;border-bottom:1px solid #21262d;margin-bottom:3px">'
        f'{_tickers_html}'
        f'<span style="margin-left:auto;font-size:0.65rem;color:#6e7681">'
        f'{current_market_status}</span></div>',
        unsafe_allow_html=True
    )


def fetch_and_update_tickers():
    """v83 FIX: this function was labelled 'legacy... kept for backward
    compatibility' but is still actively called in 4 places — including
    inside the main auto-pilot loop's 60-second refresh cycle, meaning it
    fired roughly once a minute all day. Unlike market_cache.py's prefetch
    loop (already restricted to NIFTY 50 in a previous fix), this function
    historically fetched non-NIFTY symbols directly via REST and bypassed
    cache-first routing. That was the actual
    remaining source of periodic non-NIFTY API calls. Restricted to NIFTY
    only — BANKNIFTY/FINNIFTY/SENSEX ticker rows will now just show "—"
    since nothing populates them, which is the intended outcome for a
    NIFTY-only setup. Current behavior uses _get_live_price_cache_first()
    so the path is WS/MarketCache first, REST only as fallback.
    """
    for sym in ["NIFTY"]:
        val, _src = _get_live_price_cache_first(sym, max_ws_age=10.0, allow_rest=True)
        if val and val > 0:
            st.session_state.top_tickers[sym] = f"₹{float(val):,.2f}"
        else:
            # DB fallback
            for tf in ("15m", "5m", "1D"):
                try:
                    fb = api_helper.get_data_from_db(sym, tf)
                    if fb is not None and not fb.empty:
                        st.session_state.top_tickers[sym] = f"₹{fb['close'].iloc[-1]:,.2f} (DB)"
                        break
                except Exception:
                    pass
            else:
                st.session_state.top_tickers[sym] = "—"

# Initial ticker load on first page render
if not st.session_state.tickers_initialized:
    st.session_state.tickers_initialized = True
    try:
        fetch_and_update_tickers()
    except Exception:
        pass


# ─────────────────────────────────────────────────────────────────────────────
# OPTION LTP
# ─────────────────────────────────────────────────────────────────────────────
def _get_option_ltp(contract, df=None):
    val, src = _get_live_price_cache_first(contract, max_ws_age=15.0, allow_rest=True)
    if val and val > 0:
        return float(val), src
    if df is not None and not df.empty:
        return _safe_float(df["close"].iloc[-1]), "DB"
    return None, "FAIL"


# ─────────────────────────────────────────────────────────────────────────────
# OPTION ANALYSIS
# ─────────────────────────────────────────────────────────────────────────────
def _build_option_analysis(df, raw_signal, live_price=None):
    if df.empty or len(df) < 2:
        return {"momentum_desc": "No data", "volume_desc": "No data",
                "trend_desc": "No data", "bias_desc": "No data",
                "summary": "Insufficient data."}

    data = df.copy()
    if "EMA_9"  not in data.columns:
        data["EMA_9"]  = data["close"].ewm(span=9,  adjust=False).mean()
    if "ATR"    not in data.columns:
        data["ATR"]    = strategies.calculate_atr(data, 14)
    if "ADX"    not in data.columns:
        data["ADX"]    = strategies.calculate_adx(data, 14)
    if "Vol_SMA" not in data.columns:
        data["Vol_SMA"] = data["volume"].rolling(10).mean().shift(1)

    curr       = data.iloc[-1]
    prev       = data.iloc[-2]
    curr_close = _safe_float(live_price, _safe_float(curr["close"]))
    prev_close = _safe_float(prev["close"])
    ema9       = _safe_float(curr.get("EMA_9"))
    adx        = _safe_float(curr.get("ADX"))
    atr        = _safe_float(curr.get("ATR"))
    curr_vol   = _safe_float(curr.get("volume"))
    avg_vol    = _safe_float(curr.get("Vol_SMA"), 1.0)
    vol_ratio  = curr_vol / avg_vol if avg_vol > 0 else 1.0

    trend    = "Bullish" if curr_close > ema9 else ("Bearish" if curr_close < ema9 else "Neutral")
    momentum = "High momentum" if adx >= 30 else ("Rising momentum" if adx >= 20 else "Weak momentum")
    vol_desc = ("Heavy volume build-up" if vol_ratio >= 1.4 else
                "Strong volume"         if vol_ratio >= 1.1 else
                "Normal volume"         if vol_ratio >= 0.85 else "Volume fading")
    delta = curr_close - prev_close
    if   delta > 0 and vol_ratio > 1.2:  bias = "Short covering / long build-up"
    elif delta > 0 and vol_ratio < 0.85: bias = "Long unwinding"
    elif delta < 0 and vol_ratio > 1.2:  bias = "Short build-up"
    elif delta < 0 and vol_ratio < 0.85: bias = "Profit-taking"
    else:                                 bias = "Mixed order flow"

    return {
        "momentum_desc": momentum, "volume_desc": vol_desc,
        "trend_desc": trend, "bias_desc": bias,
        "summary": f"{momentum}, {trend} bias, {vol_desc}. {bias}. ATR {atr:.2f}, ADX {adx:.1f}, LTP ₹{curr_close:,.2f}.",
        "adx": adx, "atr": atr, "vol_ratio": round(vol_ratio, 2),
        "price": curr_close, "prev_price": prev_close,
    }


# ─────────────────────────────────────────────────────────────────────────────
# ALERT ENGINE
# ─────────────────────────────────────────────────────────────────────────────
STRAT_STATS = {
    "Vol_Squeeze":    "🌋 75% Win | 1:5 RR",
    "FO_Sniper":      "🚀 72% Win | 1:3 RR",
    "Momentum_Rider": "🔥 65% Win | 1:4 RR",
    "EMA_Trend":      "📈 55% Win | 1:2 RR",
    "Pattern_Rec":    "🔎 60% Win (Est)",
    "Support_Resist": "🛡️ 68% Win (Est)",
    "Volume_Profile": "📊 60% Win (Est)",
    "Ichimoku":       "☁️ 58% Win (Est)",
    "RSI_Divergence": "📈 62% Win (Est)",
    "BB_Reversion":   "🎪 59% Win (Est)",
    # Fast-fire strategies
    "Vol_Explosion":  "🔥 75% Win | Explosion",
    "Momentum_Burst": "🚀 70% Win | Burst",
    "MULTI-STRAT BUY":"⚡ 78% Win | Consensus",
    "MULTI-STRAT SELL":"⚡ 78% Win | Consensus",
}

# NOTE: Min Accuracy Filter compares STRAT_STATS win rate against the slider.
# Example: FO_Sniper = 72%. Filter = 70% → PASS. Filter = 75% → BLOCKED.
# Vol_Explosion and Momentum_Burst bypass this filter (they're fast-fire signals
# that depend on market conditions, not historical win rates).
# WATCH alerts (partial consensus) always bypass the filter.


def log_new_alert(contract, strategy, signal, edge_stats, entry=0, sl=0, target=0, min_acc=0):
    match = re.search(r"(\d+)%", str(edge_stats))
    if match and int(match.group(1)) < min_acc:
        return
    # ── Time-based dedup: same signal type within 3 min → skip ─────────────────
    # Prevents Sync Feed button / near-threshold reruns from spamming Alert Log.
    # Previously every page rerender would add a new WATCH-SELL/BUY row.
    import time as _t_ld
    _now_ld   = _t_ld.time()
    _sig_type = ("BUY" if "BUY" in strategy.upper()
                 else "SELL" if "SELL" in strategy.upper() else "OTHER")
    _dedup_key   = f"_log_dedup_{contract}_{_sig_type}"
    _last_logged = st.session_state.get(_dedup_key, 0)
    if (_now_ld - _last_logged) < 180:   # 3-minute dedup window
        return
    st.session_state[_dedup_key] = _now_ld
    for ex in st.session_state.live_alerts:
        if ex.get("Contract") == contract and ex.get("Signal") == signal and ex.get("Status") == "OPEN":
            return
    st.session_state.live_alerts.insert(0, {
        "Time": datetime.now().strftime("%H:%M:%S"), "Contract": contract,
        "Entry_Time": datetime.now().strftime("%d-%b %H:%M"), "Exit_Time": "-",
        "Strategy": strategy, "Signal": signal or "Live alert",
        "Entry": _fmt_rupee(entry), "Stop Loss": _fmt_rupee(sl), "Target": _fmt_rupee(target),
        "Exit": "-", "Invested": "N/A",
        "Invested Exact": None,
        "Profit (₹)": "-", "Profit %": "-", "ROI %": "N/A",
        "Status": "OPEN", "Bars": "-", "Exit Reason": "-",
        "Summary": edge_stats, "Action Notes": "New live entry alert", "raw_time": datetime.now(),
    })
    if len(st.session_state.live_alerts) > 60:
        st.session_state.live_alerts = st.session_state.live_alerts[:60]


def _update_trailing_alert(alert, analysis, live_signal):
    if alert.get("Status") not in ("OPEN", "TRAILING", "HOLDING"):
        return alert
    curr_price   = analysis.get("price", 0.0)
    action       = live_signal.get("action", "WAIT")
    sl           = _safe_float(alert.get("Current Stop Loss", alert.get("Stop Loss", 0)))
    tgt          = _safe_float(alert.get("Current Target",   alert.get("Target", 0)))
    tsl_trigger  = _safe_float(live_signal.get("tsl_trigger", 0))
    tsl_trail    = _safe_float(live_signal.get("tsl_trail",   0))

    alert.update({
        "Current Price": curr_price, "Momentum": analysis.get("momentum_desc"),
        "Volume": analysis.get("volume_desc"), "Trend": analysis.get("trend_desc"),
        "Bias": analysis.get("bias_desc"), "Summary": analysis.get("summary"),
        "Last Update": datetime.now().strftime("%H:%M:%S"),
        "ATR": f"{analysis.get('atr', 0):.2f}", "ADX": f"{analysis.get('adx', 0):.1f}",
        "Volume Ratio": analysis.get("vol_ratio"),
    })

    if action == "BUY":
        if tsl_trigger > 0 and curr_price >= tsl_trigger:
            new_sl = round(curr_price - tsl_trail, 2)
            if new_sl > sl:
                sl = new_sl
                alert["Status"]       = "TRAILING"
                alert["Action Notes"] = "Trailing SL engaged"
        if curr_price >= tgt:
            alert["Status"] = "TARGET READY"
            alert["Action Notes"] = "Target price reached"
    elif action == "SELL":
        if tsl_trigger > 0 and curr_price <= tsl_trigger:
            new_sl = round(curr_price + tsl_trail, 2)
            if new_sl < sl:
                sl = new_sl
                alert["Status"]       = "TRAILING"
                alert["Action Notes"] = "Trailing SL engaged"
        if curr_price <= tgt:
            alert["Status"] = "TARGET READY"
            alert["Action Notes"] = "Target price reached"
    else:
        alert["Action Notes"] = "Monitoring market"

    alert["Current Stop Loss"] = sl
    alert["Current Target"]    = tgt
    return alert


def _should_close_alert(alert):
    if alert.get("Status") not in ("OPEN", "TRAILING", "TARGET READY"):
        return None
    action = alert.get("Action", "WAIT")
    cp     = _safe_float(alert.get("Current Price", 0))
    csl    = _safe_float(alert.get("Current Stop Loss", alert.get("Stop Loss", 0)))
    ctgt   = _safe_float(alert.get("Current Target",   alert.get("Target", 0)))
    if action == "BUY":
        if cp <= csl:  return "STOP LOSS HIT"
        if cp >= ctgt: return "TARGET HIT"
    elif action == "SELL":
        if cp >= csl:  return "STOP LOSS HIT"
        if cp <= ctgt: return "TARGET HIT"
    return None



# ── Trade Cooldown Engine ─────────────────────────────────────────────────────
# After any close (SL hit, Guardian exit, Manual Exit), the contract enters a
# cooldown period. The scanner will not re-register a new alert during cooldown.
# This prevents the "18 re-entries in 70 minutes" loop.
_TRADE_COOLDOWN: dict = {}   # module-level backup (resets on file reload)
_TRADE_COOLDOWN_CLOSED_AT: dict = {}

def _enter_cooldown_legacy_disabled(contract: str, minutes: int = 10):
    # Default reduced 30→10 minutes. After SL/Guardian exit, the scanner can
    # re-enter after 10 min. Configurable via sidebar "Re-entry Cooldown" slider.
    """Block re-entry for `minutes` minutes after a close.
    Stored in BOTH module-level dict AND session_state for resilience.
    """
    _exp = datetime.now() + timedelta(minutes=minutes)
    _TRADE_COOLDOWN[contract] = _exp
    try:
        if "_trade_cooldown" not in st.session_state:
            st.session_state["_trade_cooldown"] = {}
        st.session_state["_trade_cooldown"][contract] = _exp
    except Exception:
        pass
    # v79: log the actual minutes + expiry used. If you ever see a contract
    # re-register seconds after a close, check this line first — if it says
    # "minutes=0" the Re-entry Cooldown slider is set to 0 for this session,
    # not a code bug. If it says minutes=10 (or whatever you configured) but
    # re-registration still happens within that window, THAT'S the bug to
    # report, with this exact log line attached.
    _log(f"[Cooldown] {contract} — entering {minutes}min cooldown, "
         f"re-entry allowed after {_exp.strftime('%H:%M:%S')}")

def _in_cooldown_legacy_disabled(contract: str) -> tuple:
    """Returns (bool, minutes_remaining). True = still cooling down.
    Checks module-level AND session_state (whichever expires later wins).
    """
    _now = datetime.now()
    exp = _TRADE_COOLDOWN.get(contract)
    try:
        _ss_cd = st.session_state.get("_trade_cooldown", {})
        _ss_exp = _ss_cd.get(contract)
        if _ss_exp and (_exp is None if False else True) and (_ss_exp if exp is None else _ss_exp > exp):
            exp = _ss_exp
    except Exception:
        pass
    if exp and _now < exp:
        return True, (exp - _now).total_seconds() / 60
    return False, 0


def _coerce_dt(value):
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except Exception:
            return None
    return None


def _configured_reentry_cooldown_mins(default: int = 5) -> int:
    try:
        raw = int(st.session_state.get("_reentry_cooldown_mins", default))
    except Exception:
        raw = int(default)
    return max(2, min(10, raw))


def _enter_cooldown(contract: str, minutes: int | None = None):
    """Record the actual close time; eligibility is recalculated from current config."""
    configured = _configured_reentry_cooldown_mins() if minutes is None else max(2, min(10, int(minutes)))
    closed_at = datetime.now()
    exp = closed_at + timedelta(minutes=configured)
    _TRADE_COOLDOWN[contract] = exp
    _TRADE_COOLDOWN_CLOSED_AT[contract] = closed_at
    try:
        st.session_state.setdefault("_trade_cooldown", {})[contract] = exp
        st.session_state.setdefault("_trade_cooldown_closed_at", {})[contract] = closed_at
    except Exception:
        pass
    _log(
        f"[Cooldown] {contract} entering configured={configured}m cooldown "
        f"closed_at={closed_at.strftime('%H:%M:%S')} eligible_after={exp.strftime('%H:%M:%S')}"
    )


def _cooldown_status(contract: str) -> dict:
    configured = _configured_reentry_cooldown_mins()
    now = datetime.now()
    closed_at = _TRADE_COOLDOWN_CLOSED_AT.get(contract)
    exp = _TRADE_COOLDOWN.get(contract)
    try:
        closed_at = closed_at or _coerce_dt((st.session_state.get("_trade_cooldown_closed_at", {}) or {}).get(contract))
        exp = exp or _coerce_dt((st.session_state.get("_trade_cooldown", {}) or {}).get(contract))
    except Exception:
        pass

    if closed_at is None and exp and now < exp:
        legacy_remaining = (exp - now).total_seconds()
        if legacy_remaining > configured * 60:
            _TRADE_COOLDOWN.pop(contract, None)
            try:
                (st.session_state.get("_trade_cooldown", {}) or {}).pop(contract, None)
            except Exception:
                pass
            return {
                "blocked": False,
                "configured_minutes": configured,
                "elapsed_seconds": 0.0,
                "remaining_seconds": 0.0,
                "source": "legacy_long_cooldown_cleared",
            }
        closed_at = now - timedelta(seconds=max(0.0, configured * 60 - legacy_remaining))

    if not closed_at:
        return {
            "blocked": False,
            "configured_minutes": configured,
            "elapsed_seconds": 0.0,
            "remaining_seconds": 0.0,
            "source": "none",
        }

    elapsed = max(0.0, (now - closed_at).total_seconds())
    remaining = max(0.0, configured * 60 - elapsed)
    blocked = remaining > 0
    if not blocked:
        _TRADE_COOLDOWN.pop(contract, None)
        _TRADE_COOLDOWN_CLOSED_AT.pop(contract, None)
        try:
            (st.session_state.get("_trade_cooldown", {}) or {}).pop(contract, None)
            (st.session_state.get("_trade_cooldown_closed_at", {}) or {}).pop(contract, None)
        except Exception:
            pass
    return {
        "blocked": blocked,
        "configured_minutes": configured,
        "elapsed_seconds": elapsed,
        "remaining_seconds": remaining,
        "source": "closed_at",
    }


def _in_cooldown(contract: str) -> tuple:
    status = _cooldown_status(contract)
    return bool(status["blocked"]), float(status["remaining_seconds"]) / 60.0


def _close_live_alert(contract, alert, reason, cooldown_minutes: int = 5):
    """
    Close a live alert, stop its Guardian, enter re-entry cooldown.
    cooldown_minutes: how long before the scanner can re-enter this contract.
    """
    alert.update({
        "Status":       "CLOSED",
        "Exit Reason":  reason,
        "Exit Price":   alert.get("Current Price", alert.get("Entry", 0)),
        "Exit Time":    datetime.now().strftime("%d-%b %H:%M"),
        "Action Notes": reason,
    })
    _exit_price_val = _safe_float(alert.get("Exit Price", 0))
    _entry_val      = _safe_float(alert.get("Entry", 0))
    _pnl_pct_val    = (_exit_price_val - _entry_val) / _entry_val * 100 if _entry_val > 0 else 0
    # v79 FIX: was hardcoded "* 75" (1 lot), ignoring the actual position size.
    # Guardian Analytics / Trade History showed P&L roughly 17x too small for
    # any trade sized above 1 lot (e.g. ₹+259 instead of the correct ₹+4,485
    # for a 20-lot trade) because every closed trade's profit was calculated
    # as if it were always exactly 1 lot of 75, regardless of what Lots/LotSz
    # the trade was actually sized and shown as. Now uses the real qty.
    _qty_val   = int(alert.get("_lots", 1) or 1) * int(alert.get("_lot_size", api_helper.NIFTY_LOT_SIZE) or api_helper.NIFTY_LOT_SIZE)
    _pnl_rs_val     = (_exit_price_val - _entry_val) * _qty_val if _entry_val > 0 else 0
    _metric_row = {
        "Entry": alert.get("Entry"),
        "entry_price": alert.get("Entry"),
        "profit_inr": _pnl_rs_val,
        "quantity": alert.get("quantity"),
        "qty": alert.get("qty"),
        "trade_quantity": alert.get("trade_quantity"),
        "filled_quantity": alert.get("filled_quantity"),
        "lot_count": alert.get("lot_count"),
        "lot_size": alert.get("lot_size"),
        "lots": alert.get("lots"),
        "_lots": alert.get("_lots"),
        "_lot_size": alert.get("_lot_size"),
        "_qty": alert.get("_qty"),
    }
    _invested_val = api_helper.calculate_invested_amount(_metric_row)
    _roi_pct_val = api_helper.calculate_trade_roi_pct(_metric_row)
    _new_entry = {
        "Time":        datetime.now().strftime("%H:%M:%S"),
        "Contract":    alert.get("Contract"),
        "Entry_Time":  alert.get("Arrival Time", "-"),
        "Exit_Time":   alert.get("Exit Time"),
        "Strategy":    alert.get("Strategy"),
        "Signal":      alert.get("Signal"),
        "Entry":       _fmt_rupee(alert.get("Entry")),
        "Stop Loss":   _fmt_rupee(alert.get("Current Stop Loss")),
        "Target":      _fmt_rupee(alert.get("Current Target")),
        "Exit":        _fmt_rupee(alert.get("Exit Price")),
        "Invested":    api_helper.format_compact_inr(_invested_val) if _invested_val is not None else "N/A",
        "Invested Exact": _invested_val,
        "Profit (₹)":  f"₹{_pnl_rs_val:+.0f}",
        "Profit %":    f"{_pnl_pct_val:+.2f}%",
        "ROI %":       f"{_roi_pct_val:+.2f}%" if _roi_pct_val is not None else "N/A",
        "Status":      "CLOSED",
        "Bars":        "-",
        "Exit Reason": reason,
        "Summary":     alert.get("Summary", ""),
        "Action Notes":alert.get("Action Notes", ""),
        "raw_time":    datetime.now(),
    }
    # Deduplication: don't insert if same contract+entry+reason exists from last 30s
    _now_ts = datetime.now()
    _is_dup = any(
        (x.get("Contract") == _new_entry["Contract"] and
         x.get("Entry") == _new_entry["Entry"] and
         x.get("Exit Reason","") == reason and
         (_now_ts - x.get("raw_time", _now_ts)).total_seconds() < 30)
        for x in st.session_state.live_alerts[:5]
    )
    if not _is_dup:
        st.session_state.live_alerts.insert(0, _new_entry)
    if len(st.session_state.live_alerts) > 60:
        st.session_state.live_alerts = st.session_state.live_alerts[:60]

    # ── Clear Premium Box "TRIGGERED!" display for this contract ─────────────
    # When an alert closes (SL hit / manual / force-exit), clear the corresponding
    # _live_ce_alert or _live_pe_alert from session_state. Without this, the
    # Premium Box fragment keeps showing "Vol_Explosion TRIGGERED!" even after exit.
    try:
        if "CE" in contract.upper():
            st.session_state["_live_ce_alert"] = None
        elif "PE" in contract.upper():
            st.session_state["_live_pe_alert"] = None
    except Exception:
        pass

    # ── Persist closed trade to DB for cross-session recall ─────────────────
    # Without this, the Alert Log is empty after every restart.
    try:
        api_helper.save_closed_trade(alert, reason, _pnl_pct_val, _pnl_rs_val)
    except Exception as _se:
        _log(f"[Close] save_closed_trade failed: {_se}")

    # ── Stop the Guardian thread for this contract ────────────────────────────
    _guardian_stopped = False
    _guardian_registry_removed = False
    if GUARDIAN_AVAILABLE:
        try:
            gm = get_or_create_manager()
            gm.stop_guardian(contract)
            _guardian_stopped = True
            # v86 FIX: verify the stop actually took effect. If a guardian for
            # this exact contract is STILL alive in the singleton's registry
            # after stop_guardian() returns, something desynced (e.g. a
            # rogue/duplicate manager instance elsewhere previously registered
            # it, or a race with a near-simultaneous restart). Force-stop it
            # directly here rather than leaving a ghost thread running forever
            # with no DB row and nothing else able to find it again.
            with gm._lock:
                _ghost_bot = gm._guardians.get(contract)
            if _ghost_bot is not None and _ghost_bot.is_alive():
                _log(f"[Close] {contract} guardian still alive after stop_guardian() "
                     f"— force-stopping directly.")
                _ghost_bot.stop()
                with gm._lock:
                    gm._guardians.pop(contract, None)
                    _guardian_registry_removed = True
            else:
                _guardian_registry_removed = True
        except Exception as _sge:
            _log(f"[Close] stop_guardian({contract!r}) failed: {_sge}")

    # ── Enter re-entry cooldown ────────────────────────────────────────────────
    # Prevents the scanner from immediately re-opening the same trade after close.
    _enter_cooldown(contract, minutes=cooldown_minutes)

    _db_closed = False
    _active_registry_removed = False
    try:
        api_helper.delete_open_live_alert_state(contract)
        _db_closed = True
    finally:
        _active_registry_removed = st.session_state.open_live_alerts.pop(contract, None) is not None
    _log(
        f"[AlertCloseLifecycle] alert_id={alert.get('UUID') or alert.get('Alert ID') or contract} "
        f"contract={contract} reason={reason} db_closed={_db_closed} "
        f"active_registry_removed={_active_registry_removed} guardian_stopped={_guardian_stopped} "
        f"guardian_registry_removed={_guardian_registry_removed} ui_refresh_requested=True"
    )


# ── Signal Rejection Report ──────────────────────────────────────────────────
# Every rejected signal candidate gets logged here. Displayed in Live Control
# so you can see WHY signals didn't fire instead of guessing.
_REJECTION_LOG: list = []   # [{time, contract, strategy, signal, reason, bs, conf, advantage}]
_LAST_REJECTION_REASON: dict = {}   # v92 FIX: {contract: reason} for the most recent
                                     # rejection, so callers can show the REAL reason
                                     # instead of re-deriving a generic guess.

def _bump_rejection_stat(stat_key: str) -> None:
    """Safely increment an Alert Rejection Monitor counter."""
    try:
        api_helper._alert_rejection_stats[stat_key] = api_helper._alert_rejection_stats.get(stat_key, 0) + 1
    except Exception:
        pass

def _push_rejection_detail(contract: str, strategy: str, live_signal: dict, reason: str, detail: str = "") -> None:
    """Append one normalized detail row for the sidebar Alert Rejection Monitor."""
    try:
        _sig = live_signal if isinstance(live_signal, dict) else {}
        _rej = {
            "time":       datetime.now().strftime("%H:%M:%S"),
            "contract":   str(contract or "")[-16:],
            "strategy":   strategy,
            "reason":     reason,
            "detail":     detail or _sig.get("signal", "—"),
            "confidence": _sig.get("confidence", "—"),
            "bull_score": _sig.get("bull_score", _sig.get("bs", "—")),
            "signal":     _sig.get("signal", "—"),
        }
        api_helper._alert_rejection_log.append(_rej)
        if len(api_helper._alert_rejection_log) > api_helper._REJECTION_LOG_MAX:
            api_helper._alert_rejection_log.pop(0)
    except Exception:
        pass

def _set_latest_signal_outcome(
    status: str,
    action: str = "",
    reason: str = "",
    contract: str = "",
    strategy: str = "",
    signal_text: str = "",
    confidence=None,
    bull_score=None,
) -> None:
    """Store the latest registration outcome so alert banners can reflect reality."""
    try:
        st.session_state["_latest_signal_outcome"] = {
            "ts": time.time(),
            "status": str(status or ""),
            "action": str(action or ""),
            "reason": str(reason or ""),
            "contract": str(contract or ""),
            "strategy": str(strategy or ""),
            "signal_text": str(signal_text or ""),
            "confidence": confidence,
            "bull_score": bull_score,
        }
    except Exception:
        pass


def _current_global_entry_gate_policy(min_acc: int = 0) -> dict:
    """Return the published global entry gate without changing strategy evaluation."""
    try:
        snapshot = st.session_state.get("_latest_authority_snapshot") or {}
    except Exception:
        snapshot = {}
    decision = snapshot.get("decision") or snapshot.get("last_global_decision") or {}
    gate = str(decision.get("entry_gate", "ALLOW_NEW_ALERTS") or "ALLOW_NEW_ALERTS").upper()
    reason = str(decision.get("entry_gate_reason", "normal") or "normal")
    global_state = str(snapshot.get("state") or snapshot.get("global_state") or "UNKNOWN").upper()
    portfolio_risk = decision.get("portfolio_risk_score", snapshot.get("portfolio_risk_score"))
    system_risk = decision.get("system_risk_score", snapshot.get("system_risk_score"))
    daily_drawdown = None
    exposure = None
    if isinstance(snapshot.get("portfolio"), dict):
        daily_drawdown = snapshot["portfolio"].get("daily_drawdown")
        exposure = snapshot["portfolio"].get("gross_exposure")
    effective_min_acc = int(min_acc or 0)
    caution_floor = effective_min_acc
    if gate == "CAUTION_NEW_ALERTS":
        caution_floor = max(effective_min_acc, 80)
        effective_min_acc = caution_floor
    return {
        "gate": gate,
        "reason": reason,
        "global_state": global_state,
        "portfolio_risk": portfolio_risk,
        "system_risk": system_risk,
        "daily_drawdown": daily_drawdown,
        "exposure": exposure,
        "effective_min_acc": effective_min_acc,
        "caution_floor": caution_floor,
    }


def _enforce_global_entry_gate(contract: str, strategy: str, live_signal: dict, min_acc: int = 0) -> tuple[bool, int]:
    """Apply global entry permission at signal handoff only, not during strategy calculation."""
    policy = _current_global_entry_gate_policy(min_acc=min_acc)
    gate = policy["gate"]
    if gate == "BLOCK_NEW_ALERTS":
        reason = (
            f"Global entry gate BLOCK_NEW_ALERTS: {policy['reason']} "
            f"(state={policy['global_state']} portfolio_risk={policy['portfolio_risk']} "
            f"system_risk={policy['system_risk']})"
        )
        _log(
            f"[GlobalEntryGate] state={policy['global_state']} gate={gate} reason={policy['reason']} "
            f"portfolio_risk={policy['portfolio_risk']} system_health={policy['system_risk']} "
            f"daily_drawdown={policy['daily_drawdown']} exposure={policy['exposure']} contract={contract}"
        )
        _log_signal_rejection(contract, strategy, live_signal, reason)
        _bump_rejection_stat("global_gate")
        _push_rejection_detail(
            contract,
            strategy,
            live_signal,
            "Global Entry Gate",
            detail=f"{gate} | {policy['global_state']} | {policy['reason']}",
        )
        return False, int(policy["effective_min_acc"])
    if gate == "CAUTION_NEW_ALERTS" and int(policy["effective_min_acc"]) > int(min_acc or 0):
        _log(
            f"[GlobalEntryGate] state={policy['global_state']} gate={gate} reason={policy['reason']} "
            f"portfolio_risk={policy['portfolio_risk']} system_health={policy['system_risk']} "
            f"daily_drawdown={policy['daily_drawdown']} exposure={policy['exposure']} "
            f"contract={contract} effective_min_acc={policy['effective_min_acc']}"
        )
    return True, int(policy["effective_min_acc"])


def _authority_gate_compact_label(value: str) -> str:
    gate = str(value or "").upper()
    mapping = {
        "ALLOW_NEW_ALERTS": "ALLOW",
        "CAUTION_NEW_ALERTS": "CAUTION",
        "BLOCK_NEW_ALERTS": "BLOCK",
    }
    return mapping.get(gate, gate or "UNKNOWN")


def _log_signal_rejection(contract: str, strategy: str, live_signal: dict, reason: str):
    """Record why a signal was rejected for display in Signal Rejection Report.

    v95: Also pushes to api_helper._alert_rejection_log so the Alert Rejection
    Monitor sidebar panel can show a detailed table, not just aggregate counts.
    """
    # v92 FIX: also log immediately to the API log stream
    _sig_for_log = dict(live_signal) if isinstance(live_signal, dict) else {}
    _sig_for_log.setdefault("contract", contract)
    _sig_for_log.setdefault("strategy", strategy)
    _sig_for_log.setdefault("action", _sig_for_log.get("action", ""))
    try:
        _log(f"[Rejected] {contract} ({strategy}) — {reason}")
    except Exception:
        pass
    try:
        _FRAGMENT_AUDIT_STATE["last_result_ts"] = datetime.now().strftime("%H:%M:%S")
        _FRAGMENT_AUDIT_STATE["last_contract"] = contract
        _FRAGMENT_AUDIT_STATE["last_strategy"] = strategy
        _FRAGMENT_AUDIT_STATE["last_action"] = str(_sig_for_log.get("action", "?"))
        _FRAGMENT_AUDIT_STATE["last_status"] = "blocked"
        _FRAGMENT_AUDIT_STATE["last_reason"] = reason
        _FRAGMENT_AUDIT_STATE["last_detail"] = _signal_audit_summary(_sig_for_log)
        _feature_log("register", "blocked", reason, contract=contract, strategy=strategy)
    except Exception:
        pass
    try:
        _LAST_REJECTION_REASON[contract] = reason
    except Exception:
        pass
    _set_latest_signal_outcome(
        status="blocked",
        action=str(_sig_for_log.get("action", "")),
        reason=reason,
        contract=contract,
        strategy=strategy,
        signal_text=str(_sig_for_log.get("signal", "")),
        confidence=_sig_for_log.get("confidence"),
        bull_score=_sig_for_log.get("bull_score", _sig_for_log.get("bs")),
    )
    try:
        _REJECTION_LOG.append({
            "Time":       datetime.now().strftime("%H:%M:%S"),
            "Contract":   contract[-12:],
            "Strategy":   strategy,
            "Signal":     _sig_for_log.get("signal", "?"),
            "BullScore":  _sig_for_log.get("bull_score", _sig_for_log.get("bs", "?")),
            "Confidence": _sig_for_log.get("confidence", "?"),
            "Advantage":  _sig_for_log.get("advantage", "?"),
            "Reason":     reason,
        })
        if len(_REJECTION_LOG) > 200:
            _REJECTION_LOG.pop(0)
    except Exception:
        pass
    _push_rejection_detail(contract, strategy, _sig_for_log, reason, detail=_signal_audit_summary(_sig_for_log))

def get_rejection_report() -> list:
    return list(reversed(_REJECTION_LOG))

def _signal_audit_summary(live_signal: dict) -> str:
    """Compact summary used by fragment-to-registration audit logs."""
    try:
        if not isinstance(live_signal, dict):
            return "signal=?"
        return (
            f"contract={live_signal.get('contract', '?')} "
            f"strategy={live_signal.get('strategy', '?')} "
            f"action={live_signal.get('action', '?')} "
            f"buy_count={live_signal.get('buy_count', '?')} "
            f"thr={live_signal.get('alert_threshold', '?')} "
            f"entry={_safe_float(live_signal.get('entry', 0)):.2f}"
        )
    except Exception:
        return "signal=?"


def _latest_df_age_seconds(df: pd.DataFrame) -> float | None:
    if df is None or df.empty:
        return None
    try:
        _ts = pd.Timestamp(df.index[-1])
        if _ts.tzinfo is not None:
            _ts = _ts.tz_localize(None)
        return max((datetime.now() - _ts.to_pydatetime()).total_seconds(), 0.0)
    except Exception:
        return None


def _decorate_signal_for_admission(signal: dict,
                                   *,
                                   contract: str,
                                   option_type: str,
                                   candidate_state: dict,
                                   signal_text: str,
                                   symbol: str,
                                   timeframe: str) -> dict:
    out = dict(signal or {})
    out["contract"] = contract
    out["option_type"] = option_type
    out["signal"] = out.get("signal") or signal_text
    out["underlying_symbol"] = symbol
    out["timeframe"] = timeframe
    out["stage1_candidate_direction"] = candidate_state.get("candidate_direction")
    out["buy_count"] = int(candidate_state.get("buy_count", 0) or 0)
    out["sell_count"] = int(candidate_state.get("sell_count", 0) or 0)
    out["alert_threshold"] = int(candidate_state.get("alert_threshold", 0) or 0)
    out["buy_strategies"] = list(candidate_state.get("buy_strategies", []))
    out["sell_strategies"] = list(candidate_state.get("sell_strategies", []))
    out["agreeing_strategies"] = list(candidate_state.get("buy_strategies" if option_type == "CE" else "sell_strategies", []))
    out["opposing_strategies"] = list(candidate_state.get("sell_strategies" if option_type == "CE" else "buy_strategies", []))
    out["agreeing_families"] = list(candidate_state.get("agreeing_families", []))
    out["opposing_families"] = list(candidate_state.get("opposing_families", []))
    out["strategy_families"] = dict(candidate_state.get("strategy_families", {}) or {})
    out["candidate_reason"] = str(candidate_state.get("reason", "") or "")
    out.setdefault("_generated_at", time.time())
    return out


def _candidate_audit_record(*,
                            contract: str,
                            live_signal: dict,
                            pipeline: dict,
                            spot_price: float | None,
                            option_price: float | None,
                            registered_alert_id: str = "") -> dict:
    predictive = dict((pipeline or {}).get("predictive_result") or {})
    current = dict((pipeline or {}).get("current_decision") or {})
    score_signature = {
        "final_score": round(float(predictive.get("final_predictive_score") or 0.0), 1),
        "base_score": round(float(predictive.get("base_predictive_score") or 0.0), 1),
        "current_final": round(float(current.get("final_admission_score") or 0.0), 1) if current.get("final_admission_score") is not None else None,
    }
    failure_signature = {
        "current_failed": current.get("failed_scores", {}),
        "current_missing": current.get("missing_scores", []),
        "current_bool": current.get("boolean_failures", []),
        "v2_floor_failures": predictive.get("hard_floor_failures", []),
        "v2_missing": predictive.get("missing_inputs", []),
        "v2_decision": predictive.get("decision"),
    }
    key_payload = {
        "contract": contract,
        "side": live_signal.get("option_type"),
        "buy_count": live_signal.get("buy_count"),
        "sell_count": live_signal.get("sell_count"),
        "agreeing": sorted(live_signal.get("agreeing_strategies", []) or []),
        "opposing": sorted(live_signal.get("opposing_strategies", []) or []),
        "candle_ts": str(live_signal.get("latest_candle_ts") or live_signal.get("candidate_candle_ts") or ""),
        "decision": predictive.get("decision"),
        "failure_signature": failure_signature,
        "score_signature": score_signature,
    }
    dedupe_key = hashlib.sha256(json.dumps(key_payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    candidate_ts = str(predictive.get("candidate_timestamp") or datetime.now().isoformat(timespec="seconds"))
    return {
        "candidate_id": str(live_signal.get("candidate_id") or dedupe_key),
        "dedupe_key": dedupe_key,
        "timestamp": candidate_ts,
        "market_date": datetime.now().strftime("%Y-%m-%d"),
        "symbol": str(live_signal.get("underlying_symbol") or st.session_state.get("_selected_asset", "NIFTY 50")),
        "side": str(live_signal.get("option_type") or ""),
        "contract": contract,
        "profile": str((pipeline or {}).get("profile") or ""),
        "mode": str((pipeline or {}).get("mode") or ""),
        "current_decision": "ALLOW" if (pipeline or {}).get("current_allowed") else "BLOCK",
        "v2_decision": str(predictive.get("decision") or "BLOCK"),
        "comparison": str((pipeline or {}).get("comparison") or ""),
        "buy_count": int(live_signal.get("buy_count", 0) or 0),
        "sell_count": int(live_signal.get("sell_count", 0) or 0),
        "threshold_value": int(live_signal.get("alert_threshold", 0) or 0),
        "user_threshold": int(predictive.get("user_threshold", live_signal.get("alert_threshold", 0)) or 0),
        "effective_threshold": int(predictive.get("effective_threshold", live_signal.get("alert_threshold", 0)) or 0),
        "agreeing_strategies": list(live_signal.get("agreeing_strategies", []) or []),
        "opposing_strategies": list(live_signal.get("opposing_strategies", []) or []),
        "agreeing_families": list(live_signal.get("agreeing_families", []) or []),
        "scores": {
            "current": current.get("scores", {}),
            "predictive": {
                "strategy_consensus_score": predictive.get("strategy_consensus_score"),
                "underlying_direction_score": predictive.get("underlying_direction_score"),
                "option_premium_strength_score": predictive.get("option_premium_strength_score"),
                "confidence_score": predictive.get("confidence_score"),
                "entry_health_score": predictive.get("entry_health_score"),
                "data_quality_score": predictive.get("data_quality_score"),
                "option_suitability_score": predictive.get("option_suitability_score"),
            },
        },
        "sub_scores": dict(predictive.get("sub_scores", {}) or {}),
        "bonuses": dict(predictive.get("bonuses", {}) or {}),
        "penalties": dict(predictive.get("penalties", {}) or {}),
        "base_score": predictive.get("base_predictive_score"),
        "final_score": predictive.get("final_predictive_score"),
        "required_score": predictive.get("required_predictive_score"),
        "weakest_component": predictive.get("weakest_component"),
        "failure_reasons": {
            "current_reason": current.get("reason"),
            "v2_reason": predictive.get("reason"),
            "current_failed_scores": current.get("failed_scores", {}),
            "current_missing_scores": current.get("missing_scores", []),
            "v2_hard_floor_failures": predictive.get("hard_floor_failures", []),
            "v2_missing_inputs": predictive.get("missing_inputs", []),
        },
        "spot_price_at_candidate": spot_price,
        "option_price_at_candidate": option_price,
        "target_price": _safe_float((live_signal or {}).get("target", 0), None),
        "stop_loss_price": _safe_float((live_signal or {}).get("sl", 0), None),
        "current_reason": current.get("reason"),
        "v2_reason": predictive.get("reason"),
        "registered_alert_id": registered_alert_id,
    }


def _log_alert_admission(contract: str, strategy: str, decision: dict, allowed: bool, *, index_df: pd.DataFrame, option_df: pd.DataFrame) -> None:
    try:
        idx_ts = str(index_df.index[-1]) if index_df is not None and not index_df.empty else "missing"
        opt_ts = str(option_df.index[-1]) if option_df is not None and not option_df.empty else "missing"
        key = "|".join([
            str(decision.get("option_type", "")),
            str(contract or ""),
            str(decision.get("threshold", "")),
            str(sorted((decision.get("failed_scores") or {}).items())),
            str(decision.get("missing_scores") or []),
            str(decision.get("boolean_failures") or []),
            idx_ts,
            opt_ts,
        ])
        if st.session_state.get("_last_alert_admission_log_key") == key:
            return
        st.session_state["_last_alert_admission_log_key"] = key
        _scores = decision.get("scores", {}) or {}
        _failed = decision.get("failed_scores", {}) or {}
        _failed_txt = ",".join(f"{k}:{v}" for k, v in _failed.items())
        _missing_txt = ",".join(str(x) for x in (decision.get("missing_scores") or []))
        _bool_txt = ",".join(str(x) for x in (decision.get("boolean_failures") or []))
        _log(
            f"[AlertAdmission] {'PASS' if allowed else 'BLOCK'} "
            f"type={decision.get('option_type','?')} threshold={int(decision.get('threshold', 0) or 0)} "
            f"strategies={_scores.get('buy_count', 0)}B/{_scores.get('sell_count', 0)}S "
            f"consensus={_scores.get('strategy_consensus_score', 'missing')} "
            f"direction={_scores.get('underlying_direction_score', 'missing')} "
            f"option_strength={_scores.get('option_premium_strength_score', 'missing')} "
            f"confidence={_scores.get('confidence_score', 'missing')} "
            f"entry_health={_scores.get('entry_health_score', 'missing')} "
            f"data_quality={_scores.get('data_quality_score', 'missing')} "
            f"final={decision.get('final_admission_score', 'missing')} "
            f"failed={_failed_txt or '-'} missing={_missing_txt or '-'} bool={_bool_txt or '-'} "
            f"strategy={strategy}"
        )
    except Exception:
        pass

def _resolve_fragment_registration_context(pending_reg: dict):
    """Rebuild the inputs required by _register_live_alert from a fragment signal."""
    contract = str((pending_reg or {}).get("contract", "") or "")
    timeframe = st.session_state.get("_selected_tf", "5m")
    reg_signal = dict(pending_reg or {})
    sig_df = api_helper.get_data_from_db(contract, timeframe_key=timeframe) if contract else pd.DataFrame()
    live_price, price_src = _get_option_ltp(contract, df=sig_df)
    if live_price and live_price > 0:
        reg_signal["entry"] = live_price
    candidate_state = dict(st.session_state.get("_index_alert_candidate") or {})
    if contract.upper().endswith("CE"):
        option_type = "CE"
    elif contract.upper().endswith("PE"):
        option_type = "PE"
    else:
        option_type = str(reg_signal.get("option_type", "") or "").upper()
    reg_signal = _decorate_signal_for_admission(
        reg_signal,
        contract=contract,
        option_type=option_type,
        candidate_state=candidate_state,
        signal_text=str(reg_signal.get("signal") or ""),
        symbol=str(reg_signal.get("underlying_symbol") or st.session_state.get("_selected_asset", "NIFTY 50")),
        timeframe=str(reg_signal.get("timeframe") or timeframe),
    )
    analysis = _build_option_analysis(
        sig_df,
        reg_signal,
        live_price=live_price or _safe_float(reg_signal.get("entry", 0)),
    )
    return reg_signal, analysis, sig_df, price_src


def _register_live_alert(contract, strat, live_signal, analysis,
                          min_acc=0, df_for_conditions=None):
    """Register a live alert and capture entry conditions via Module 5+6."""
    # ── Re-entry cooldown gate ───────────────────────────────────────────────
    # After any close (SL hit, Manual Exit, Guardian exit), the contract enters
    # a cooldown to prevent the scanner from immediately re-opening the same trade.
    _cooldown = _cooldown_status(contract)
    if _cooldown["blocked"]:
        _elapsed = _cooldown["elapsed_seconds"]
        _remaining_seconds = _cooldown["remaining_seconds"]
        _configured = _cooldown["configured_minutes"]
        _log_signal_rejection(contract, strat, live_signal,
                              f"Cooldown blocked | configured={_configured}m | "
                              f"elapsed={int(_elapsed // 60)}m {int(_elapsed % 60)}s | "
                              f"remaining={int(_remaining_seconds // 60)}m {int(_remaining_seconds % 60)}s | "
                              f"strategy={strat} | contract={contract}")
        try:
            api_helper._alert_rejection_stats["cooldown"] =                 api_helper._alert_rejection_stats.get("cooldown", 0) + 1
        except Exception:
            pass
        return False  # v79 FIX: registration blocked

    _gate_allowed, _effective_min_acc = _enforce_global_entry_gate(
        contract,
        strat,
        live_signal if isinstance(live_signal, dict) else {},
        min_acc=int(min_acc or 0),
    )
    if not _gate_allowed:
        return False

    edge_stats = STRAT_STATS.get(strat, "Informational only")
    state = st.session_state.open_live_alerts.get(contract, {})
    try:
        from market_intelligence import evaluate_alert_admission_pipeline, is_nse_first_hour_risk, market_now_ist
        _ct_chk = "CE" if contract.upper().endswith("CE") else "PE"
        _tf_chk = str((live_signal or {}).get("timeframe") or st.session_state.get("_selected_tf", "5m"))
        _sym_chk = str((live_signal or {}).get("underlying_symbol") or st.session_state.get("_selected_asset", "NIFTY 50") or "NIFTY 50")
        _idx_df = api_helper.get_data_from_db(_sym_chk, timeframe_key=_tf_chk)
        if (_idx_df is None or _idx_df.empty) and _sym_chk != "NIFTY 50":
            _idx_df = api_helper.get_data_from_db("NIFTY 50", timeframe_key=_tf_chk)
        try:
            _opt_age = api_helper.LIVE_FEED.get_price_age(contract)
        except Exception:
            _opt_age = None
        _opp_contract = ""
        if contract.upper().endswith("CE"):
            _opp_contract = f"{contract[:-2]}PE"
        elif contract.upper().endswith("PE"):
            _opp_contract = f"{contract[:-2]}CE"
        _opp_df = api_helper.get_data_from_db(_opp_contract, timeframe_key=_tf_chk) if _opp_contract else pd.DataFrame()
        _opp_age = _latest_df_age_seconds(_opp_df)
        _opp_strengthening = False
        try:
            if _opp_df is not None and not _opp_df.empty and len(_opp_df) >= 3 and df_for_conditions is not None and not df_for_conditions.empty and len(df_for_conditions) >= 3:
                _opp_close = pd.to_numeric(_opp_df["close"], errors="coerce").astype(float)
                _sel_close = pd.to_numeric(df_for_conditions["close"], errors="coerce").astype(float)
                _opp_ret = ((_opp_close.iloc[-1] / max(_opp_close.iloc[-3], 1e-6)) - 1.0) * 100.0
                _sel_ret = ((_sel_close.iloc[-1] / max(_sel_close.iloc[-3], 1e-6)) - 1.0) * 100.0
                _opp_strengthening = bool(_opp_ret >= 1.5 and (_sel_ret - _opp_ret) < -1.0)
        except Exception:
            _opp_strengthening = False
        _idx_age = _latest_df_age_seconds(_idx_df)
        _opt_df_age = _latest_df_age_seconds(df_for_conditions)
        _stage1_dir = str((live_signal or {}).get("stage1_candidate_direction", "") or "")
        _market_now = market_now_ist()
        _market_ctx = {
            "index_candle_age_seconds": _idx_age,
            "option_candle_age_seconds": _opt_df_age,
            "spot_age_seconds": (_MC.get("spot_age_secs", None) if _MC else None),
            "option_ltp_age_seconds": _opt_age,
            "engine_cycle_age_seconds": max(time.time() - float(st.session_state.get("_live_strategy_signal", {}).get("last_cycle_ts", 0) or 0), 0.0) if st.session_state.get("_live_strategy_signal", {}).get("last_cycle_ts") else None,
            "feed_healthy": bool((_MC and (_MC.get("spot_age_secs", 999) or 999) <= 30) or (_opt_age is not None and _opt_age <= 30)),
            "indicator_completeness_ok": bool(df_for_conditions is not None and not df_for_conditions.empty),
            "selected_contract": contract,
            "option_ltp": _safe_float((live_signal or {}).get("entry", 0)),
            "candidate_timestamp": datetime.now().isoformat(timespec="seconds"),
            "opposite_option_df": _opp_df if _opp_df is not None and not _opp_df.empty and (_opp_age is None or _opp_age <= 1800) else None,
            "days_to_expiry": int(st.session_state.get("_days_to_expiry", 7) or 7),
            "first_hour_risk": is_nse_first_hour_risk(_market_now),
            "near_market_close": (_market_now.hour * 60 + _market_now.minute) >= 900,
            "opposite_option_strengthening": _opp_strengthening,
            "boolean_safety_gates": {
                "strategy_stage_pass": _stage1_dir == _ct_chk,
                "no_directional_conflict": int((live_signal or {}).get("buy_count", 0) or 0) == 0 or int((live_signal or {}).get("sell_count", 0) or 0) == 0,
                "current_signal_not_wait": str((live_signal or {}).get("action", "") or "").upper() != "WAIT",
                "candidate_not_avoid": "AVOID" not in str((live_signal or {}).get("signal", "") or "").upper(),
                "fresh_index_data": _idx_age is not None and _idx_age <= 1800,
                "fresh_option_data": _opt_df_age is not None and _opt_df_age <= 1800,
                "valid_selected_contract": contract.upper().endswith(_ct_chk),
                "no_duplicate_active_contract": not api_helper.is_contract_open_today(contract),
                "no_unchanged_duplicate_signal": not (state and state.get("Signal") == (live_signal or {}).get("signal")),
                "reentry_cooldown_satisfied": True,
                "market_session_entry_allowed": api_helper.is_alert_registration_allowed(),
                "broker_data_feed_healthy": bool((_MC and (_MC.get("spot_age_secs", 999) or 999) <= 30) or (_opt_age is not None and _opt_age <= 30)),
                "portfolio_gate_satisfied": True,
                "existing_entry_gate_permits_alert": _gate_allowed,
            },
        }
        _mode = str(st.session_state.get("_alert_admission_mode", "PREDICTIVE_V2_SHADOW") or "PREDICTIVE_V2_SHADOW")
        _profile = str(st.session_state.get("_predictive_profile", "BALANCED") or "BALANCED")
        _pipeline = evaluate_alert_admission_pipeline(
            option_type=_ct_chk,
            accuracy_threshold=float(_effective_min_acc or 0),
            strategy_context=dict(live_signal or {}),
            index_df=_idx_df,
            option_df=df_for_conditions if df_for_conditions is not None else pd.DataFrame(),
            market_context=_market_ctx,
            mode=_mode,
            profile=_profile,
        )
        _allowed = bool(_pipeline.get("effective_allowed"))
        _admission = dict(_pipeline.get("current_decision") or {})
        _predictive = dict(_pipeline.get("predictive_result") or {})
        st.session_state["_last_predictive_admission_result"] = {
            "contract": contract,
            "strategy": strat,
            "pipeline": dict(_pipeline),
            "current_decision": dict(_admission),
            "predictive_decision": dict(_predictive),
            "live_signal": dict(live_signal or {}),
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        _log_alert_admission(contract, strat, _admission, _allowed, index_df=_idx_df, option_df=df_for_conditions if df_for_conditions is not None else pd.DataFrame())
        _log(
            f"[PredictiveAdmissionShadow] candidate_id={live_signal.get('candidate_id', contract)} "
            f"current_result={'ALLOW' if _pipeline.get('current_allowed') else 'BLOCK'} "
            f"v2_result={_predictive.get('decision', 'BLOCK')} "
            f"profile={_pipeline.get('profile', _profile)} stage1={'PASS' if _predictive.get('stage1_pass') else 'BLOCK'} "
            f"base_score={_predictive.get('base_predictive_score')} "
            f"bonus={round(sum(float(v) for v in (_predictive.get('bonuses', {}) or {}).values()), 2)} "
            f"penalty={round(sum(float(v) for v in (_predictive.get('penalties', {}) or {}).values()), 2)} "
            f"final_score={_predictive.get('final_predictive_score')} required={_predictive.get('required_predictive_score')} "
            f"floors={'PASS' if not _predictive.get('hard_floor_failures') else 'BLOCK'} "
            f"weakest={_predictive.get('weakest_component')}"
        )
        try:
            _audit_record = _candidate_audit_record(
                contract=contract,
                live_signal=dict(live_signal or {}),
                pipeline=_pipeline,
                spot_price=_safe_float((_MC.get("spot_price", 0) if _MC else 0) or 0, None),
                option_price=_safe_float((live_signal or {}).get("entry", 0), None),
            )
            api_helper.save_alert_candidate_audit(_audit_record)
            api_helper.reconcile_alert_candidate_outcomes(limit=50)
        except Exception as _audit_exc:
            _log_exc("dash._register_live_alert.candidate_audit", _audit_exc, contract)
        if not _allowed:
            _failed = _admission.get("failed_scores", {}) or {}
            _missing = _admission.get("missing_scores", []) or []
            _bools = _admission.get("boolean_failures", []) or []
            _rej_reason = (
                f"Alert admission blocked: {_pipeline.get('effective_source', _mode)} | {_admission.get('reason', 'failed')}"
                + (f" | failed={','.join(f'{k}:{v}' for k, v in _failed.items())}" if _failed else "")
                + (f" | missing={','.join(str(x) for x in _missing)}" if _missing else "")
                + (f" | bool={','.join(str(x) for x in _bools)}" if _bools else "")
                + (f" | v2={_predictive.get('decision')}:{_predictive.get('reason')}" if _predictive else "")
            )
            _log_signal_rejection(contract, strat, live_signal, _rej_reason)
            _bump_rejection_stat("low_confidence" if "confidence_score" in _failed else "acc_filter")
            return False
        if isinstance(live_signal, dict):
            _scores = _admission.get("scores", {}) or {}
            live_signal["confidence"] = _scores.get("confidence_score")
            live_signal["bull_score"] = _scores.get("underlying_bull_score")
            live_signal["entry_health_score"] = _scores.get("entry_health_score")
            live_signal["data_quality_score"] = _scores.get("data_quality_score")
            live_signal["option_premium_strength_score"] = _scores.get("option_premium_strength_score")
            live_signal["underlying_direction_score"] = _scores.get("underlying_direction_score")
            live_signal["strategy_consensus_score"] = _scores.get("strategy_consensus_score")
            live_signal["final_admission_score"] = _admission.get("final_admission_score")
            live_signal["admission_decision"] = dict(_admission)
            live_signal["predictive_admission_decision"] = dict(_predictive)
            live_signal["admission_pipeline"] = dict(_pipeline)
            live_signal["option_premium_strength_components"] = (_admission.get("components", {}) or {}).get("option_premium_strength", {})
            live_signal["entry_health_components"] = (_admission.get("components", {}) or {}).get("entry_health", {})
            live_signal["data_quality_components"] = (_admission.get("components", {}) or {}).get("data_quality", {})
    except Exception as _admission_exc:
        _log_exc("dash._register_live_alert.admission", _admission_exc, contract)
        _log_signal_rejection(contract, strat, live_signal, f"Alert admission failed closed: {type(_admission_exc).__name__}")
        return False

    entry = _safe_float(live_signal.get("entry", 0))
    sl    = _safe_float(live_signal.get("sl",    0))
    tgt   = _safe_float(live_signal.get("target",0))

    # v82 FIX: defense-in-depth safety net, requested explicitly after a code
    # review. The active CE/PE registration path already overrides entry with
    # the live tick one layer up (in _best_option_signal(), before this
    # function is ever called) — see the v79 FIX comments there. But this
    # function can also be reached directly (the dormant _auto_register_signal
    # / fragment path, and any future call site), so it should not blindly
    # trust whatever "entry" arrived in live_signal. If a live price is
    # available for this contract right now, prefer it over the signal's own
    # entry, and rebase SL/Target onto it proportionally so the original
    # risk/reward ratio is preserved instead of carrying over stale absolute
    # prices that could be far from the live premium.
    try:
        _live_ltp_chk = api_helper.LIVE_FEED.get_price(contract)
    except Exception:
        _live_ltp_chk = None
    if _live_ltp_chk and _live_ltp_chk > 0 and entry > 0 and abs(_live_ltp_chk - entry) / entry > 0.05:
        _log(f"[Registration] {contract} — signal entry ₹{entry:.2f} vs live ₹{_live_ltp_chk:.2f} "
             f"differ by {(abs(_live_ltp_chk - entry) / entry * 100):.1f}% — using live price.")
        if sl > 0:
            sl = round(_live_ltp_chk * (sl / entry), 2)
        if tgt > 0:
            tgt = round(_live_ltp_chk * (tgt / entry), 2)
        entry = _live_ltp_chk

    # v85 FIX: the [Registration] Entry=/SL=/Target= log line used to live HERE,
    # BEFORE the already-open guards below. That meant every time the strategy
    # re-detected the same setup on an ALREADY-OPEN contract (which can happen
    # every few seconds while the underlying momentum/breakout condition stays
    # true), this logged a fresh "registration" with a brand-new live entry
    # price — even though the guard a few lines down correctly rejects it and
    # creates no duplicate trade. The actual trading behavior was correct
    # (only ever one real open alert per contract); the log was just
    # extremely misleading, making it look like dozens of trades were firing
    # with different entries. Moved to fire only once the already-open guards
    # have passed — i.e. only when a registration is genuinely going through.

    # ── Re-registration guard ────────────────────────────────────────────────
    # ROOT CAUSE of Telegram spam loop:
    # Signal string contains dynamic metrics: "+304.7% over 5 candles, vol 2.0x"
    # The % changes every candle → _signal_changed=True every 2 seconds → spam.
    #
    # CORRECT RULE: If there is already an OPEN alert for this contract, the
    # scanner must NOT generate a new one — regardless of what the new signal says.
    # The existing Guardian is monitoring it. Only register when:
    #   (a) No existing alert (genuinely new position)
    #   (b) Existing alert was CLOSED (but check cooldown first)
    #   (c) Alert is a state-recovery stub (_recovered=True) needing refresh
    # ── DB-backed OPEN guard (bulletproof against session resets) ──────────
    # Session state can be cleared on WebSocket reconnect. This DB check
    # is the authoritative source: if the contract exists in the DB table,
    # the trade is OPEN and we must NOT register again.

    # ── Position Sizing Engine ─────────────────────────────────────────────────
    # Compute lot count using the user's selected sizing mode before any DB write.
    # Three modes: Fixed Lots, Capital Based (₹ per trade), Risk Based (% of account).
    _ps_entry   = _safe_float(str(live_signal.get("entry", entry)).replace("₹","").replace(",","") or entry or 100)
    _ps_sl      = _safe_float(str(live_signal.get("sl", sl)).replace("₹","").replace(",","") or sl or 0)
    _ps_lotsize = int(st.session_state.get("_lot_size", api_helper.NIFTY_LOT_SIZE))
    _ps_mode    = st.session_state.get("_sizing_mode", "Fixed Lots")
    _ps_modekey = ("fixed"   if _ps_mode == "Fixed Lots" else
                   "capital" if _ps_mode == "Capital Based" else "risk")

    _sizing = api_helper.compute_position_size(
        mode              = _ps_modekey,
        entry_price       = _ps_entry if _ps_entry > 0 else 100,
        sl_price          = _ps_sl,
        lot_size          = _ps_lotsize,
        fixed_lots        = int(st.session_state.get("_fixed_lots", 1)),
        capital_per_trade = float(st.session_state.get("_capital_per_trade", 25_000)),
        risk_pct          = float(st.session_state.get("_risk_pct", 1.0)),
        account_capital   = float(st.session_state.get("_account_capital", 5_00_000)),
    )
    _sized_lots = _sizing["lots"]
    _log(f"[Sizing] {_sizing['note']}")

    # ── Portfolio Risk Gate ────────────────────────────────────────────────────
    # Block new alerts that exceed max positions or total exposure limit.
    _port_ok, _port_reason = api_helper.check_portfolio_risk(
        open_alerts      = st.session_state.get("open_live_alerts", {}),
        new_entry        = _ps_entry,
        new_lots         = _sized_lots,
        lot_size         = _ps_lotsize,
        account_capital  = float(st.session_state.get("_account_capital", 5_00_000)),
        max_positions    = int(st.session_state.get("_max_positions", 50)),
        max_exposure_pct = float(st.session_state.get("_max_exposure_pct", 50)),
    )
    if not _port_ok:
        _rej_reason = f"Portfolio gate: {_port_reason}"
        _log(f"[Registration] BLOCKED by portfolio risk: {_port_reason}")
        _log_signal_rejection(contract, strat, live_signal, _rej_reason)
        st.toast(f"⛔ Portfolio limit: {_port_reason}", icon="🛡️")
        _bump_rejection_stat("portfolio")
        return False  # v79 FIX: registration blocked

    # Gate: Volume dry signal — Vol@Entry < 0.3× means almost zero momentum
    # Signals with near-zero volume have very low conviction and high false-signal rate.
    # Vol 0.1× = 10% of average = the signal has no volume backing = likely to reverse quickly.
    _gate_vol = live_signal.get("vol_at_entry", 0) if isinstance(live_signal, dict) else 0
    if not _gate_vol:
        _gate_vol = live_signal.get("volume_ratio", 0) if isinstance(live_signal, dict) else 0
    if _gate_vol and float(str(_gate_vol).replace("×","") or 0) < 0.3:
        _rej_reason = f"Volume dry: Vol@Entry {_gate_vol}x < 0.3x"
        _log(f"[Registration] BLOCKED {contract} — Vol@Entry {_gate_vol}× is too dry "
             f"(< 0.3×). No momentum behind this signal.")
        _log_signal_rejection(contract, strat, live_signal, _rej_reason)
        _bump_rejection_stat("acc_filter")
        return False  # v79 FIX: registration blocked

    # ── Signal data quality gates ──────────────────────────────────────────
    # Gate 0: Stale data feed suppression
    # Threshold raised 10s → 30s: WS ticks legitimately gap during reconnects,
    # lunch hour, and broker throttling. 10s caused alerts to be blocked even
    # during normal trading when the WS had a brief hiccup.
    # Before blocking, attempt a REST fallback to get a fresh spot price.
    if api_helper.is_market_hours():
        try:
            from api_helper import LIVE_FEED as _lf_stale_chk
            _spot_age_gate = _lf_stale_chk.get_price_age("NIFTY 50")
        except Exception:
            _spot_age_gate = 0
        if _spot_age_gate > 15:
            # Try cache-first before blocking — WS/MarketCache then REST fallback
            try:
                _rest_spot, _rest_src = _get_live_price_cache_first(
                    "NIFTY 50", max_ws_age=30.0, allow_rest=True)
                if _rest_spot and _rest_spot > 0:
                    _spot_age_gate = 0   # REST succeeded — allow registration
                    _log(f"[Registration] Spot stale gate bypass via {_rest_src} — allowing {contract}")
            except Exception:
                pass
        if _spot_age_gate > 30:   # Only block after 30s AND REST also failed
            _rej_reason = f"Spot stale: {_spot_age_gate:.1f}s old, REST fallback failed"
            _log(f"[Registration] BLOCKED {contract} — spot feed STALE "
                 f"({_spot_age_gate:.1f}s old, REST fallback also failed).")
            _log_signal_rejection(contract, strat, live_signal, _rej_reason)
            _bump_rejection_stat("spot_stale")
            return False

    # Gate 0b: Signal TTL — raised 10s → 30s
    # Pipeline: Strategy detects signal → sets _generated_at → page renders
    # (8-15s if near-threshold rerun) → strategy runs again → registration called.
    # At 10s, the TTL expired before registration even started in many cases.
    # 30s is still tight enough to prevent wildly stale signals while allowing
    # the full pipeline to complete.
    _sig_ts = live_signal.get("_generated_at") if isinstance(live_signal, dict) else None
    if _sig_ts is not None:
        try:
            import time as _t_ttl
            _sig_age = _t_ttl.time() - _sig_ts
            if _sig_age > 30.0:
                _rej_reason = f"Signal TTL expired: {_sig_age:.1f}s old (limit 30s)"
                _log(f"[Registration] BLOCKED {contract} — signal EXPIRED "
                     f"({_sig_age:.1f}s old, TTL=30s). Skipping stale signal.")
                _log_signal_rejection(contract, strat, live_signal, _rej_reason)
                _bump_rejection_stat("signal_ttl")
                return False
        except Exception:
            pass   # no timestamp → allow through (backward compat)

    # Gate A: SL sanity — SL must be BELOW entry for any option BUY position.
    # Low-premium options (<₹20) on expiry day: ATR formula inverts SL above entry.
    # FIX: Correct SL to entry×0.50 (50% stop) instead of blocking the trade.
    # Example: entry ₹14.95, SL ₹33.54 → corrected SL = ₹7.48
    # Guardian will monitor the corrected SL. 50% is aggressive but appropriate
    # for near-expiry options where a 50% move can happen in minutes.
    _gate_entry = _ps_entry or 0
    _gate_sl    = _ps_sl    or 0
    _gate_tgt   = _safe_float(str(live_signal.get("target", 0)).replace("₹","").replace(",","") or 0)

    if _gate_entry > 0 and _gate_sl > 0 and _gate_sl >= _gate_entry:
        _old_sl = _gate_sl
        _corrected_sl = round(_gate_entry * 0.50, 2)   # 50% of entry = max acceptable loss
        _log(f"[Registration] SL ₹{_gate_sl:.2f} >= entry ₹{_gate_entry:.2f} "
             f"— auto-corrected to ₹{_corrected_sl:.2f} (50% of entry)")
        if isinstance(live_signal, dict):
            live_signal["sl"]        = _corrected_sl
            live_signal["stop_loss"] = _corrected_sl
        _gate_sl = _corrected_sl
        _ps_sl   = _corrected_sl
        _bump_rejection_stat("sl_sanity")
        _push_rejection_detail(
            contract, strat, live_signal,
            "SL Auto-Fixed",
            detail=f"entry={_gate_entry:.2f} old_sl={_old_sl:.2f} new_sl={_corrected_sl:.2f}"
        )

    # Gate A2: Target sanity — negative or zero target means ATR formula inverted.
    # FIX: Correct TGT to entry × 3.0 (3:1 risk-reward) instead of blocking.
    # Example: entry ₹14.95, TGT -40.82 → corrected TGT = ₹44.85
    if _gate_tgt <= 0:
        _old_tgt = _gate_tgt
        _corrected_tgt = round(_gate_entry * 3.0, 2)
        _log(f"[Registration] TGT ₹{_gate_tgt:.2f} invalid "
             f"— auto-corrected to ₹{_corrected_tgt:.2f} (3× entry)")
        if isinstance(live_signal, dict):
            live_signal["target"] = _corrected_tgt
        _gate_tgt = _corrected_tgt
        _bump_rejection_stat("neg_target")
        _push_rejection_detail(
            contract, strat, live_signal,
            "Target Auto-Fixed",
            detail=f"entry={_gate_entry:.2f} old_target={_old_tgt:.2f} new_target={_corrected_tgt:.2f}"
        )

    # Gate B: Minimum 3 candles from market open (09:15 + 15 min = 09:30).
    # Early-morning signals (09:15–09:25) have insufficient history and
    # routinely produce false triggers from the opening gap.
    from datetime import timezone, timedelta
    _ist_gate = datetime.now(timezone(timedelta(hours=5, minutes=30)))
    _mins_since_open = (_ist_gate.hour - 9) * 60 + _ist_gate.minute - 15
    if 0 <= _mins_since_open < 10:   # market open but < 10 minutes elapsed
        _rej_reason = f"Too early: {_mins_since_open}m since open, need 10m"
        _log(f"[Registration] BLOCKED {contract} — too early "
             f"({_mins_since_open}m since open, need 10m for stable signals)")
        _log_signal_rejection(contract, strat, live_signal, _rej_reason)
        _bump_rejection_stat("too_early")
        st.toast(f"⏳ Signal too early ({_mins_since_open}m since open). "
                 f"Waiting 10 minutes for stable data.", icon="⏰")
        return False  # v79 FIX: registration blocked

    # ── GUARD: Market hours check — block after-hours re-registrations ────
    # Prevents the Watchdog from firing new Telegram alerts at 17:31 PM
    # when it re-detects an open contract from DB after market close.
    if not api_helper.is_alert_registration_allowed():
        from datetime import timezone, timedelta
        _ist_now = datetime.now(timezone(timedelta(hours=5, minutes=30)))
        # Dedup: after being blocked for market hours, suppress same contract
        # for 5 minutes. Without this, every 3s rerender = another BLOCKED log entry.
        # From today's logs: 15:03→15:21 = 108 identical "BLOCKED" messages.
        _mh_dedup_key = f"_mh_block_{contract}"
        import time as _mh_t
        _last_mh_block = st.session_state.get(_mh_dedup_key, 0)
        if (_mh_t.time() - _last_mh_block) < 300:   # 5-minute silence per contract
            return   # silent skip — no log spam
        st.session_state[_mh_dedup_key] = _mh_t.time()
        _rej_reason = f"After hours: IST {_ist_now.strftime('%H:%M')} outside 09:15-15:15"
        _log(f"[Registration] BLOCKED {contract} — outside alert window "
             f"(IST {_ist_now.strftime('%H:%M')}). Alerts allowed 09:15–15:15 only.")
        _log_signal_rejection(contract, strat, live_signal, _rej_reason)
        _bump_rejection_stat("market_hours")
        return False  # v79 FIX: registration blocked

    try:
        if api_helper.is_contract_open_today(contract):
            # Restore to session state if missing (handles session reset)
            if contract not in st.session_state.open_live_alerts:
                _restored = api_helper.load_open_live_alerts().get(contract, {})
                if _restored:
                    st.session_state.open_live_alerts[contract] = _restored
            _bump_rejection_stat("dedup")
            _log_signal_rejection(contract, strat, live_signal,
                                  "DB guard: contract already OPEN in database")
            return False
    except Exception:
        pass

    _is_recovered    = state.get("_recovered", False)
    _already_open    = (state and state.get("Status") == "OPEN" and not _is_recovered)

    if _already_open:
        _bump_rejection_stat("dedup")
        _log_signal_rejection(contract, strat, live_signal,
                              "Session guard: Already OPEN — Guardian monitoring active position")
        return False  # v79 FIX: registration blocked

    # v85 FIX: this is the correct place for the diagnostic log — only reached
    # once every already-open/cooldown/market-hours guard above has passed,
    # meaning a registration is genuinely about to happen (new alert, or a
    # _recovered stub being refreshed).
    _log(f"[Registration] {contract} Entry=₹{entry:.2f} SL=₹{sl:.2f} Target=₹{tgt:.2f} "
         f"Strategy={strat}")

    if not state or _is_recovered:

        # Compute entry conditions (Module 5+6) if options DF provided
        entry_conditions = ""
        entry_bull_score = 0
        entry_confidence = 0
        entry_conf_tier  = ""
        entry_snap_store = {}
        ct = "CE" if contract.upper().endswith("CE") else "PE"

        if df_for_conditions is not None and not df_for_conditions.empty:
            try:
                from market_intelligence import (calculate_trade_confidence,
                                                  calculate_trend_strength,
                                                  capture_market_snapshot)
                ts_r = calculate_trend_strength(df_for_conditions)
                cf_r = calculate_trade_confidence(df_for_conditions, option_type=ct)
                entry_bull_score = ts_r.get("bull_score", 0)
                entry_confidence = cf_r.get("confidence", 0)
                entry_conf_tier  = cf_r.get("tier", "")
                factors = cf_r.get("factors", {})
                cond_parts = [
                    f"{k}{'✅' if v.get('pass') else ('⚠' if v.get('points',0)>=10 else '❌')}({v.get('points',0)})"
                    for k, v in factors.items()
                ]
                entry_conditions = (
                    f"BullScore={entry_bull_score} | Conf={entry_confidence}/100 [{entry_conf_tier}] | "
                    f"{' '.join(cond_parts)} | ADX={analysis.get('adx',0):.1f} Vol={analysis.get('vol_ratio',1.0):.1f}×"
                )
                entry_snap_store = capture_market_snapshot(df_for_conditions, live_price=entry, label=f"{ct} entry")
            except Exception:
                entry_conditions = f"ADX={analysis.get('adx',0):.1f} Vol={analysis.get('vol_ratio',1.0):.1f}×"

        state = {
            "Contract": contract, "Strategy": strat,
            "Signal": live_signal.get("signal", "Unknown"),
            "Entry": entry, "Stop Loss": sl, "Target": tgt,
            "Current Stop Loss": sl, "Current Target": tgt,
            "Original Hard SL": sl,
            "Guardian Dynamic SL": sl,
            "Manual SL": 0.0,
            "Authority Protection SL": 0.0,
            "Current Price": analysis.get("price", entry),
            "Status": "OPEN", "Action": live_signal.get("action", "WAIT"),
            "Last Update": datetime.now().strftime("%H:%M:%S"),
            "Summary": analysis.get("summary", ""), "Momentum": analysis.get("momentum_desc", ""),
            "Volume": analysis.get("volume_desc", ""), "Trend": analysis.get("trend_desc", ""),
            "Bias": analysis.get("bias_desc", ""),
            "ADX": f"{analysis.get('adx', 0):.1f}", "ATR": f"{analysis.get('atr', 0):.2f}",
            "Volume Ratio": analysis.get("vol_ratio", 1.0),
            "Action Notes": "New live entry alert",
            "Arrival Time": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "tsl_trigger": live_signal.get("tsl_trigger", 0),
            "tsl_trail":   live_signal.get("tsl_trail",   0),
            "Historical Edge": edge_stats, "raw_time": datetime.now(),
            # Entry conditions (new)
            "Entry Conditions": entry_conditions,
            "Entry Bull Score": entry_bull_score,
            "Entry Confidence": entry_confidence,
            "Entry Conf Tier":  entry_conf_tier,
            "Entry Snapshot":   entry_snap_store,
            "Alert Threshold selected": live_signal.get("alert_threshold"),
            "Accuracy Filter selected": _effective_min_acc,
            "BUY count": live_signal.get("buy_count"),
            "SELL count": live_signal.get("sell_count"),
            "Agreeing Strategies": list(live_signal.get("agreeing_strategies", []) or []),
            "Opposing Strategies": list(live_signal.get("opposing_strategies", []) or []),
            "Agreeing Families": list(live_signal.get("agreeing_families", []) or []),
            "Opposing Families": list(live_signal.get("opposing_families", []) or []),
            "Candidate Direction": live_signal.get("stage1_candidate_direction"),
            "Candidate Reason": live_signal.get("candidate_reason"),
            "Strategy Consensus Score": live_signal.get("strategy_consensus_score"),
            "Underlying Bull Score": live_signal.get("bull_score"),
            "Underlying Direction Score": live_signal.get("underlying_direction_score"),
            "Option Premium Strength Score": live_signal.get("option_premium_strength_score"),
            "Confidence Score": live_signal.get("confidence"),
            "Entry Health Score": live_signal.get("entry_health_score"),
            "Data Quality Score": live_signal.get("data_quality_score"),
            "Setup Quality Score": (live_signal.get("admission_decision", {}) or {}).get("scores", {}).get("setup_quality_score"),
            "Final Admission Score": live_signal.get("final_admission_score"),
            "Admission Decision": dict(live_signal.get("admission_decision", {}) or {}),
            "Predictive Admission Decision": dict(live_signal.get("predictive_admission_decision", {}) or {}),
            "Admission Pipeline": dict(live_signal.get("admission_pipeline", {}) or {}),
            "Admission Timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "Index Candle Timestamp": str(_idx_df.index[-1]) if _idx_df is not None and not _idx_df.empty else "",
            "Option Candle Timestamp": str(df_for_conditions.index[-1]) if df_for_conditions is not None and not df_for_conditions.empty else "",
        }
        state["_recovered"] = False   # freshly registered — no longer a recovery stub
        # ── UUID-based atomic commit (Priority: DB → Session → Guardian → Telegram) ──
        # The reviewer identified that Telegram was firing before the DB was saved.
        # If an exception occurred between steps, Telegram went out but the contract
        # never appeared in the table (DB was LAST). Fixed by making DB FIRST.
        import uuid as _uuid_mod
        state["alert_uuid"]        = _uuid_mod.uuid4().hex[:8].upper()
        # ── Sizing data persisted with alert ──────────────────────────────────
        state["_lots"]             = _sized_lots
        state["_qty"]              = _sizing["qty"]
        state["_lot_size"]         = _ps_lotsize
        state["_capital_required"] = _sizing["capital_required"]
        state["_risk_total"]       = _sizing["risk_total"]
        state["_sizing_note"]      = _sizing["note"]
        # ── STAGE 1: Persist to DB (MUST be first) ──────────────────────────
        try:
            api_helper.save_alert_full_state(state)
            api_helper.log_alert_stage(state["alert_uuid"], contract, "DB_SAVED", "OK",
                                        f"entry={entry:.2f} sl={sl:.2f}")
            _feature_log("register_db", "saved", f"uuid={state['alert_uuid']} entry={entry:.2f} sl={sl:.2f}", contract=contract, strategy=strat)
        except Exception as _e:
            _log(f"[Registration] STAGE 1 DB_SAVED FAILED for {contract}: {_e}")
            api_helper.log_alert_stage(state["alert_uuid"], contract, "DB_SAVED", "FAILED", str(_e))
            _feature_log("register_db", "save_failed", str(_e), contract=contract, strategy=strat)
            # Still continue — session state is the fallback

        # ── STAGE 2: Update session state ────────────────────────────────────
        st.session_state.open_live_alerts[contract] = state
        try:
            api_helper.log_alert_stage(state["alert_uuid"], contract, "SESSION_UPDATED", "OK")
        except Exception as _e862:
            _log_exc("dash.api_helper.log_alert_stage(sta", _e862)
        _feature_log("register_session", "updated", f"status={state.get('Status', '')} entry={entry:.2f} target={tgt:.2f}", contract=contract, strategy=strat)
        log_new_alert(contract, strat, live_signal.get("signal", ""), edge_stats,
                      entry=entry, sl=sl, target=tgt, min_acc=min_acc)
        # Tell market cache to start fetching live prices for this contract
        try:
            if _MC:
                _MC.set_watch_contracts(list(st.session_state.open_live_alerts.keys()))
        except Exception as _e:
            _log(f"[Registration] market cache watch update failed: {_e}")

        # ── STAGE 3: Trigger notification (Layer 1 + Telegram + Voice) ─────
        # LAST — only fires after DB and session state are fully committed.
        try:
            _nm_reg = st.session_state.get("_notif_manager")
            if _nm_reg is None:
                from notifications import get_notification_manager
                _nm_reg = get_notification_manager(
                    tg_token   = st.session_state.get("_tg_token",""),
                    tg_chat_id = st.session_state.get("_tg_chat_id",""),
                )
                st.session_state["_notif_manager"] = _nm_reg
            if _nm_reg:
                _nm_reg.notify_entry(
                    contract, entry,
                    bull_score  = entry_bull_score,
                    confidence  = entry_confidence,
                    health      = 90,
                    pe_threat   = 20,
                    survival    = 80.0,
                )
                api_helper.log_alert_stage(
                    state.get("alert_uuid","?"), contract, "TELEGRAM_SENT", "OK",
                    f"BS={entry_bull_score} conf={entry_confidence}")
                _feature_log("notify", "telegram_sent", f"bull={entry_bull_score} conf={entry_confidence}", contract=contract, strategy=strat)
        except Exception as _ne:
            _log(f"[Registration] TELEGRAM_SENT FAILED for {contract}: {_ne}")
            api_helper.log_alert_stage(
                state.get("alert_uuid","?"), contract, "TELEGRAM_SENT", "FAILED", str(_ne))
            _feature_log("notify", "telegram_failed", str(_ne), contract=contract, strategy=strat)

        # ── Start Trade Guardian Bot for this alert ────────────────────────
        # RULE: every registered alert MUST have a guardian. No exceptions.
        # Previous bug: entry_snap_stored (NameError typo) silently swallowed by
        # except Exception → guardian NEVER started → "Guardian not active".
        try:
            opp = ""
            if contract.upper().endswith("CE"):
                opp = contract[:-2] + "PE"
            elif contract.upper().endswith("PE"):
                opp = contract[:-2] + "CE"

            # Get or create guardian_manager (self-healing if absent)
            # v86 FIX: the exception fallback here used to construct a BRAND
            # NEW GuardianManager() directly (bypassing the process-wide
            # singleton entirely). Any guardian started under that rogue
            # instance becomes permanently invisible to everything else in
            # the system that correctly calls get_or_create_manager() —
            # the Watchdog, the orphan-reconciliation pass, and critically
            # _close_live_alert()'s gm.stop_guardian(contract) call. The
            # thread keeps running forever: monitoring fine on its own, but
            # uncontrollable, since nothing else can ever find it again.
            # This is the most likely explanation for guardians that show
            # as "alive" during reconciliation long after their alert
            # should have closed. Fixed: retry the singleton getter instead
            # of ever constructing a disconnected instance.
            gm_inst = st.session_state.get("guardian_manager")
            if gm_inst is None and GUARDIAN_AVAILABLE:
                try:
                    gm_inst = get_or_create_manager()
                    st.session_state.guardian_manager = gm_inst
                except Exception as _e923:
                    _log_exc("dash.st.session_state.guardian_mana", _e923)
                    try:
                        import time as _gm_retry_t
                        _gm_retry_t.sleep(0.2)
                        gm_inst = get_or_create_manager()   # retry singleton, never fork a new instance
                        st.session_state.guardian_manager = gm_inst
                    except Exception as _e924:
                        _log_exc("dash.get_or_create_manager.retry", _e924)
                        gm_inst = None

            if gm_inst is not None:
                gm_inst.start_guardian(
                    contract          = contract,
                    entry_price       = entry,
                    entry_snapshot    = entry_snap_store,
                    strategy          = strat,
                    # v79 FIX: was hardcoded lots=1, lot_size=75 at the PRIMARY
                    # registration path used for every new live alert. This meant
                    # the Guardian thread's own internal exit execution (Authority
                    # Mode auto-exit calls api_helper.execute_market_exit using
                    # self.lots/self.lot_size) was COMPLETELY DISCONNECTED from
                    # whatever the user actually configured in Position Sizing —
                    # always treating every position as 1 lot of 75, regardless
                    # of the real size. In LIVE (non-paper) mode this would place
                    # an exit order for the wrong quantity entirely.
                    lots              = int(state.get("_lots", 1) or 1),
                    lot_size          = int(state.get("_lot_size", api_helper.NIFTY_LOT_SIZE) or api_helper.NIFTY_LOT_SIZE),
                    opposite_contract = opp,
                    # v84 FIX: this is THE PRIMARY path hit for every new live
                    # trade — and it was missing target_price/partial_booking
                    # entirely. start_guardian() defaults
                    # partial_booking_enabled=False, so every single live
                    # trade silently had partial booking disabled regardless
                    # of the sidebar "📊 Partial Profit Booking" toggle. This
                    # is the actual reason the feature appeared to "not work"
                    # in live trading.
                    target_price            = _safe_float(state.get("Target", 0)),
                    partial_booking_enabled = bool(st.session_state.get("_partial_booking_enabled", True)),
                    partial_booking_pct     = int(st.session_state.get("_partial_booking_pct", 50)),
                    authority_mode     = bool(st.session_state.get("_authority_mode_global", False)),
                    manual_override    = (st.session_state.get("_authority_trade_overrides", {}) or {}).get(contract),
                    restored_authority_state = _authority_restored_trade_state(contract),
                )
                api_helper.log_alert_stage(
                    state.get("alert_uuid","?"), contract, "GUARDIAN_STARTED", "OK",
                    f"opp={opp}")
                _feature_log("guardian", "guardian_started", f"opp={opp or '-'} lots={int(state.get('_lots', 1) or 1)}", contract=contract, strategy=strat)
        except Exception as _ge:
            # Log but don't crash — Guardian failure never blocks the alert
            _log(f"[Registration] GUARDIAN_STARTED FAILED for {contract}: {_ge}")
            api_helper.log_alert_stage(
                state.get("alert_uuid","?"), contract, "GUARDIAN_STARTED", "FAILED", str(_ge))
            _feature_log("guardian", "guardian_failed", str(_ge), contract=contract, strategy=strat)

    _update_trailing_alert(state, analysis, live_signal)
    st.session_state.open_live_alerts[contract] = state
    # Update DB with trailing SL / analysis enrichments
    # (The initial save was already done in the STAGE 1 commit above)
    api_helper.save_alert_full_state(state)
    # v79 FIX: previously this function returned nothing on every path —
    # callers (the CE/PE registration blocks) unconditionally set
    # `registered = True` right after calling this, regardless of whether
    # it actually succeeded or hit one of the early-return blocks above
    # (cooldown, accuracy filter, portfolio risk, stale price, market hours,
    # already-open...). That meant the Premium Box's "🔥 STRATEGY TRIGGERED!"
    # banner — and the Entry/SL/Target it shows — could be displaying a
    # BLOCKED attempt's signal data as if it were a live, freshly-registered
    # trade. Now callers can check this and only mark registered=True when
    # a position genuinely was just created.
    _FRAGMENT_AUDIT_STATE["last_result_ts"] = datetime.now().strftime("%H:%M:%S")
    _FRAGMENT_AUDIT_STATE["last_status"] = "registered"
    _FRAGMENT_AUDIT_STATE["last_reason"] = ""
    _FRAGMENT_AUDIT_STATE["last_detail"] = f"{contract} {strat} entry={entry:.2f} target={tgt:.2f}"
    _feature_log("register", "registered", f"entry={entry:.2f} sl={sl:.2f} target={tgt:.2f}", contract=contract, strategy=strat)
    _set_latest_signal_outcome(
        status="registered",
        action=str(live_signal.get("action", "")) if isinstance(live_signal, dict) else "",
        contract=contract,
        strategy=strat,
        signal_text=str(live_signal.get("signal", "")) if isinstance(live_signal, dict) else "",
        confidence=(live_signal.get("confidence") if isinstance(live_signal, dict) else None),
        bull_score=(
            live_signal.get("bull_score", live_signal.get("bs"))
            if isinstance(live_signal, dict) else None
        ),
    )
    return True


def _refresh_open_alerts(df_map):
    """
    Refresh price and health for every open alert.
    """
    # ── Session state guard ────────────────────────────────────────────────
    # open_live_alerts MUST exist before doing anything. Guard every access.
    # AttributeError happens when script is interrupted mid-initialization.
    _ola = st.session_state.get("open_live_alerts")
    if not isinstance(_ola, dict):
        st.session_state["open_live_alerts"] = {}
        return   # Nothing to refresh yet
    if not _ola:
        return

    # ── Step 1: Fetch live prices for ALL active alert contracts in one batch
    active_contracts = list(_ola.keys())
    if not active_contracts:
        return

    try:
        batch = api_helper.get_multiple_live_prices(active_contracts)
    except Exception:
        batch = {}

    for contract, alert in list(st.session_state.get("open_live_alerts", {}).items()):
        # ── Get fresh live price (independent of ATM scan) ────────────────
        raw_price = batch.get(contract)
        if _is_live_val(raw_price):
            live_price   = float(raw_price)
            price_source = "LIVE"
        else:
            # Session expired or API error → fall back to latest DB candle
            try:
                _df_fb = api_helper.get_data_from_db(contract, timeframe_key="5m")
                if _df_fb is not None and not _df_fb.empty:
                    live_price = float(_df_fb["close"].iloc[-1])
                    # Check how stale the candle is
                    _last_ts = pd.to_datetime(_df_fb.index[-1] if hasattr(_df_fb.index[-1], 'timestamp') else _df_fb.index[-1])
                    _age_min = (pd.Timestamp.now() - _last_ts).total_seconds() / 60
                    price_source = f"STALE({_age_min:.0f}m)" if _age_min > 6 else "DB"
                else:
                    live_price   = _safe_float(alert.get("Current Price", alert.get("Entry", 0)))
                    price_source = "FROZEN"
            except Exception:
                live_price   = _safe_float(alert.get("Current Price", alert.get("Entry", 0)))
                price_source = "FROZEN"

        alert["Current Price"] = live_price
        alert["Price Source"]  = price_source
        alert["Last Update"]   = datetime.now().strftime("%H:%M:%S")

        # ── SL / Target check with fresh price ────────────────────────────
        csl  = _safe_float(alert.get("Current Stop Loss", alert.get("Stop Loss", 0)))
        ctgt = _safe_float(alert.get("Target", 0))

        if csl > 0 and live_price > 0 and live_price <= csl:
            reason = f"SL hit at ₹{live_price:.2f} (SL=₹{csl:.2f})"
            _close_live_alert(contract, alert, reason,
                              cooldown_minutes=_configured_reentry_cooldown_mins())
            continue
        if ctgt > 0 and live_price > 0 and live_price >= ctgt:
            reason = f"Target reached ₹{live_price:.2f} ≥ ₹{ctgt:.2f}"
            _close_live_alert(contract, alert, reason,
                              cooldown_minutes=_configured_reentry_cooldown_mins())
            continue

        # ── If also in df_map, do the full signal re-evaluation ──────────
        if contract in df_map:
            update   = df_map[contract]
            df, live_signal, _ = (update if len(update) == 3 else (*update, None))
            analysis  = _build_option_analysis(df, live_signal, live_price=live_price)
            alert     = _update_trailing_alert(alert, analysis, live_signal)

        reason = _should_close_alert(alert)
        if reason:
            _close_live_alert(contract, alert, reason,
                              cooldown_minutes=_configured_reentry_cooldown_mins())
            continue

        st.session_state.get("open_live_alerts", {})[contract] = alert
        api_helper.save_alert_full_state(alert)


def _collect_active_alert_render_items(alert_map: dict | None) -> list[tuple[str, dict]]:
    """Return active alerts once, deduped by stable lifecycle identity."""
    items: list[tuple[str, dict]] = []
    seen_alert_ids: set[str] = set()
    for contract, alert in (alert_map or {}).items():
        if not isinstance(alert, dict):
            continue
        status = str(alert.get("Status", "OPEN") or "OPEN").upper()
        if status == "CLOSED":
            continue
        stable_alert_id = str(
            alert.get("UUID")
            or alert.get("Alert ID")
            or alert.get("Trade ID")
            or contract
        )
        if stable_alert_id in seen_alert_ids:
            _log(f"[AlertIdentity] duplicate_render_rejected alert_id={stable_alert_id} contract={contract}")
            continue
        seen_alert_ids.add(stable_alert_id)
        items.append((contract, alert))
    return items


def _render_open_alerts():
    """Render the Active Live Alerts section from the main page only."""
    _render_call_id = int(st.session_state.get("_render_open_alerts_call_id", 0) or 0) + 1
    st.session_state["_render_open_alerts_call_id"] = _render_call_id
    _items = _collect_active_alert_render_items(st.session_state.get("open_live_alerts", {}) or {})
    _roa_last_count = int(st.session_state.get("_render_open_alerts_last_count", -1))
    _roa_last_ts = float(st.session_state.get("_render_open_alerts_last_ts", 0.0) or 0.0)
    _roa_now = time.time()
    if _roa_last_count != len(_items) or (_roa_now - _roa_last_ts) > 30.0:
        st.session_state["_render_open_alerts_last_count"] = len(_items)
        st.session_state["_render_open_alerts_last_ts"] = _roa_now
        _log(
            f"[RenderOpenAlerts] render_call_id={_render_call_id} "
            f"python_object_id={id(_render_open_alerts)} "
            f"main_rerun_id={int(st.session_state.get('_main_rerun_id', 0) or 0)} "
            f"fragment_name=main_owner thread_name={threading.current_thread().name} "
            f"timestamp={datetime.now().isoformat()} open_alert_count={len(_items)} "
            f"alert_ids={[str(a.get('UUID') or a.get('Alert ID') or c) for c, a in _items]} "
            f"container_context=live_control"
        )
    # ── Process pending Guardian Bot actions ──────────────────────────────────
    # Guardians run in daemon threads. On every render, drain their action queue.
    if GUARDIAN_AVAILABLE and "guardian_manager" in st.session_state:
        try:
            gm = st.session_state.guardian_manager
            for ga in gm.get_pending_actions():
                contract = ga.contract
                if contract in st.session_state.open_live_alerts:
                    alert_state = st.session_state.open_live_alerts[contract]
                    # Update SL if guardian recommended trailing
                    if ga.action == "PRICE_STALE":
                        alert_state["Price Source"]   = ga.reason[:40]
                        alert_state["Guardian Action"] = "PRICE_STALE"
                    elif ga.action == "TRAIL_SL" and ga.new_sl:
                        cur_sl = _safe_float(alert_state.get("Current Stop Loss", 0))
                        if ga.new_sl > cur_sl:
                            _apply_effective_sl_state(
                                alert_state,
                                contract,
                                source="GUARDIAN",
                                guardian_dynamic_sl=ga.new_sl,
                            )
                            alert_state["Action Notes"] = (
                                f"Guardian trailed SL to ₹{ga.new_sl:.2f} "
                                f"(charges BE: ₹{ga.charges_breakeven:.2f})"
                            )
                            try:
                                api_helper.save_alert_full_state(alert_state)
                            except Exception:
                                pass
                    elif ga.action == "TRAIL_TARGET":
                        if ga.new_target:
                            alert_state["Current Target"] = ga.new_target
                        if ga.new_sl:
                            cur_sl = _safe_float(alert_state.get("Current Stop Loss", 0))
                            if ga.new_sl > cur_sl:
                                _apply_effective_sl_state(
                                    alert_state,
                                    contract,
                                    source="GUARDIAN_TARGET",
                                    guardian_dynamic_sl=ga.new_sl,
                                )
                        alert_state["Action Notes"] = ga.reason[:140]
                        try:
                            api_helper.save_alert_full_state(alert_state)
                        except Exception:
                            pass
                    # Authority Mode: order was actually executed.
                    # v79 FIX: this used to ONLY flip Status to CLOSED in the
                    # in-memory dict. It never called _close_live_alert(), so
                    # NONE of the real cleanup happened: the Alert Log never
                    # got an entry, Guardian Analytics/trade_history never got
                    # the trade, gm.stop_guardian() was never called (so the
                    # dead thread stayed registered in gm._guardians instead
                    # of being removed), the cooldown was never entered, and
                    # — critically — the DB row was never deleted. The
                    # Watchdog then found that still-present DB row on its
                    # next 15s scan, saw no alive guardian for it, and
                    # "restarted" a guardian for a trade that had already
                    # been exited. This is the actual cause of "Guardian
                    # restarting after the trade is closed." Routing through
                    # the same _close_live_alert() used for every other exit
                    # path fixes all of it in one place.
                    elif ga.action == "AUTHORITY_EXIT_EXECUTED":
                        alert_state["Status"]          = "CLOSED"
                        alert_state["Guardian Action"] = "AUTHORITY_EXIT_EXECUTED"
                        alert_state["Guardian Reason"] = ga.reason
                        alert_state["Exit Reason"]     = f"⚡ Authority Exit: {ga.reason}"
                        alert_state["Current Price"]   = ga.live_price
                        st.toast(f"⚡ Authority Exit: {ga.reason[:60]}", icon="⚡")
                        try:
                            _close_live_alert(contract, alert_state, alert_state["Exit Reason"])
                        except Exception as _cle:
                            _log(f"[Guardian] _close_live_alert failed after Authority exit for {contract}: {_cle}")
                        continue
                    # Flag guardian exit recommendations
                    elif ga.action in ("EXIT_PROFIT", "EXIT_EVEN", "EXIT_LOSS", "EXIT_THESIS", "EXIT_DECAY"):
                        alert_state["Guardian Action"] = ga.action
                        alert_state["Guardian Reason"] = ga.reason
                        alert_state["Guardian Urgency"] = ga.urgency
                    if getattr(ga, "health_degraded", False):
                        alert_state["Action Notes"] = f"⚠️ HEALTH ENGINE DEGRADED — {alert_state.get('Action Notes', '')}"
                        _log(f"[HealthDegraded] contract={contract} action={ga.action} "
                             f"survival={ga.survival:.1f} — fallback values used this cycle")
                    alert_state["Last Guardian Check"] = ga.timestamp.strftime("%H:%M:%S")
                    st.session_state.open_live_alerts[contract] = alert_state
        except Exception:
            pass

    # ── Process Level-1 in-app notifications from NotificationManager ───────
    if "_notif_manager" in st.session_state:
        try:
            from notifications import NLevel as _NLevel
            nm_ev = st.session_state["_notif_manager"].drain_app_events()
            for ev in nm_ev:
                # Compare the NLevel enum directly — .value returns int (e.g. 3),
                # NOT the string "CRITICAL". The old code was always False.
                if ev.level == _NLevel.CRITICAL:
                    st.toast(f"🔴 {ev.title}: {ev.body[:80]}", icon="🔴")
                elif ev.level == _NLevel.WARNING:
                    st.toast(f"⚠️ {ev.title}: {ev.body[:80]}", icon="⚠️")
                elif ev.level == _NLevel.INFO:
                    st.toast(f"🚀 {ev.title}: {ev.body[:60]}", icon="🚀")
        except Exception:
            pass

    # Session state guard
    if "open_live_alerts" not in st.session_state:
        st.session_state.open_live_alerts = {}
    if not _items:
        st.caption("")
        return

    # Guardian overview
    if GUARDIAN_AVAILABLE and "guardian_manager" in st.session_state:
        gm = st.session_state.guardian_manager
        n_active = gm.active_count
        if n_active > 0:
            st.success(f"🤖 **{n_active} Trade Guardian Bot{'s' if n_active>1 else ''} active** — monitoring every 1 second")

    # Tell market cache which contracts to keep live prices for
    try:
        if _MC:
            _MC.set_watch_contracts(list(st.session_state.open_live_alerts.keys()))
    except Exception as _e1099:
        _log_exc("dash._MC.set_watch_contracts(list(s", _e1099)

    st.markdown("### 🚨 Active Live Alerts — Trade Protection Engine")
    for contract, alert in _items:
        entry_p  = _safe_float(alert.get("Entry", 0))
        # ── Live price cascade: 4 sources in freshness priority order ─────────
        # Problem: when 23900CE is no longer the current ATM (shifted to 23950),
        # market_cache stops updating ce_ltp for 23900CE. The old code fell through
        # to stale alert state (₹91.50) while actual price was ₹85.25.
        # Fix: check FOUR sources before using stale state.
        _curr_live = 0.0
        _curr_src  = "STALE"

        # Source 1: WebSocket direct — 30s window (OTM options tick less often)
        try:
            from api_helper import LIVE_FEED as _lf_act
            _curr_ws = _lf_act.get_fresh_price(contract, max_age_seconds=30)
            if _curr_ws and _curr_ws > 0:
                _curr_live, _curr_src = _curr_ws, "WS"
        except Exception:
            pass

        # Source 2: market_cache alert_prices — tracks each open alert contract
        # separately (includes OTM contracts that are no longer the current ATM)
        if _curr_live <= 0 and _MC:
            try:
                _mc_ap, _mc_ap_src = _MC.get_alert_price(contract)
                if _mc_ap and _mc_ap > 0:
                    _curr_live, _curr_src = _mc_ap, _mc_ap_src
            except Exception:
                pass

        # Source 3: REST getLtpData — definitive but slower
        if _curr_live <= 0:
            try:
                _rest_p, _rest_src = _get_live_price_cache_first(
                    contract, max_ws_age=30.0, allow_rest=True)
                if _rest_p and _rest_p > 0:
                    _curr_live, _curr_src = float(_rest_p), _rest_src
            except Exception:
                pass

        # Source 4: Stale alert state — only when all live sources fail
        if _curr_live <= 0:
            _curr_live = _safe_float(alert.get("Current Price", entry_p))
            _curr_src  = "STALE"

        curr_p = _curr_live
        # Write fresh price back into alert state so Guardian and MTM use it
        alert["Current Price"]   = curr_p
        alert["Price Source"]    = _curr_src

        status   = alert.get("Status", "OPEN")
        trade_t  = "BUY" if alert.get("Action","BUY") == "BUY" else "SELL"
        pnl_pct  = (curr_p - entry_p) / entry_p * 100 if entry_p > 0 else 0.0

        # Entry Snapshot for TMIS + TPE
        entry_snap = alert.get("Entry Snapshot") or \
                     st.session_state.get("_tmis_snapshots", {}).get(contract)

        tmis_result = None
        tpe_result  = None
        df_alert    = None
        try:
            df_alert = api_helper.get_data_from_db(contract, "5m")
            if df_alert is None or df_alert.empty:
                df_alert = api_helper.get_data_from_db(contract, "15m")

            # v90 FIX: when an Index_Signal/IndexDriven trade registers in the
            # same instant MarketCache is still prefetching that contract's
            # candle history (a real race condition seen live — registration
            # fires before "[MarketCache] Prefetch done" logs for that symbol),
            # df_for_conditions was empty at registration time, so Entry
            # Snapshot / Entry Bull Score / Entry Confidence were stored as
            # empty/0 permanently. That blanks the entire TMIS/Decay/Energy/
            # Protect-Capital section for the trade's whole lifetime, even
            # once candle data shows up moments later — exactly what produced
            # the sparse Guardian panel. One-time backfill: if the snapshot is
            # still missing but candle data IS now available, capture it now
            # and persist it onto the alert so the panel fills in going
            # forward. This reflects current conditions rather than the exact
            # entry instant, so it's clearly labelled as backfilled.
            if not entry_snap and df_alert is not None and not df_alert.empty:
                try:
                    from market_intelligence import (calculate_trade_confidence,
                                                      calculate_trend_strength,
                                                      capture_market_snapshot)
                    _ct_bf = "CE" if contract.upper().endswith("CE") else "PE"
                    _ts_bf = calculate_trend_strength(df_alert)
                    _cf_bf = calculate_trade_confidence(df_alert, option_type=_ct_bf)
                    _bf_bull = _ts_bf.get("bull_score", 0)
                    _bf_conf = _cf_bf.get("confidence", 0)
                    _bf_tier = _cf_bf.get("tier", "")
                    _bf_snap = capture_market_snapshot(
                        df_alert, live_price=alert.get("Entry", curr_p),
                        label=f"{_ct_bf} entry (backfilled)")
                    if contract in st.session_state.open_live_alerts:
                        st.session_state.open_live_alerts[contract]["Entry Snapshot"]   = _bf_snap
                        st.session_state.open_live_alerts[contract]["Entry Bull Score"] = _bf_bull
                        st.session_state.open_live_alerts[contract]["Entry Confidence"] = _bf_conf
                        st.session_state.open_live_alerts[contract]["Entry Conf Tier"]  = _bf_tier
                        st.session_state.open_live_alerts[contract]["Entry Conditions"] = (
                            f"BullScore={_bf_bull} | Conf={_bf_conf}/100 [{_bf_tier}] "
                            f"(backfilled — candle data wasn't ready at entry)")
                        alert = st.session_state.open_live_alerts[contract]
                        entry_snap = _bf_snap
                        _log(f"[Backfill] {contract} Entry Snapshot/Bull Score/Confidence "
                             f"were never captured (no candle data at entry) — backfilled "
                             f"now: BS={_bf_bull} Conf={_bf_conf} [{_bf_tier}]")
                except Exception as _bf_exc:
                    _log_exc("dash.entry_snapshot_backfill", _bf_exc, contract)

            if df_alert is not None and not df_alert.empty and entry_snap:
                from market_intelligence import (run_tmis, evaluate_trade_survival,
                                                  calculate_trend_energy)
                tmis_result = run_tmis(entry_snap, df_alert, curr_p, trade_t)
                h_v   = tmis_result["health"]["health"] if tmis_result else 70
                rev_p = tmis_result["narrative"].get("reversal_prob",30) if tmis_result else 30
                te_v  = calculate_trend_energy(df_alert).get("energy", 50)
                tpe_result = evaluate_trade_survival(
                    entry_price   = entry_p,
                    current_price = curr_p,
                    health_score  = h_v,
                    reversal_prob = rev_p,
                    confidence    = alert.get("Entry Confidence", 50),
                    trend_energy  = te_v,
                    gamma_score   = 50,
                )
        except Exception:
            pass

        h_val  = tmis_result["health"]["health"]      if tmis_result else 0
        h_icon = tmis_result["health"]["status_icon"] if tmis_result else "⚫"
        surv   = tpe_result["survival_score"] if tpe_result else 0
        s_icon = tpe_result["status_icon"]    if tpe_result else "⚫"
        t_act  = tpe_result["action"]         if tpe_result else "—"
        in_p   = tpe_result.get("in_profit",  False) if tpe_result else False
        near_e = tpe_result.get("near_entry", False) if tpe_result else False

        auto_expand = (tpe_result and tpe_result.get("should_exit")) or \
                      (tpe_result and in_p and surv < 55) or \
                      (tmis_result and tmis_result.get("exit_now", False))

        title = (
            f"{contract}  |  Entry ₹{entry_p:,.2f} → Now ₹{curr_p:,.2f} "
            f"({'🟢 +' if pnl_pct>=0 else '🔴 '}{abs(pnl_pct):.1f}%)  |  "
            f"Health {h_icon}{h_val}/100  |  Survival {s_icon}{surv:.0f}/100"
        )
        # v75 FIX: this whole alert section runs in the MAIN script flow, which
        # reruns every ~3s. Without a key, st.expander(expanded=...) recreates
        # the widget from scratch on every rerun using whatever auto_expand
        # evaluates to AT THAT MOMENT — so the user's manual click-to-expand
        # got silently discarded the instant auto_expand went back to False.
        # Fix: bind the expander to a per-contract session_state key. Once the
        # key exists, Streamlit uses ITS value (which only the user's own click
        # changes) instead of the literal  argument on every rerun.
        # auto_expand is only allowed to UPGRADE (force-open on a real exit
        # trigger) — it never force-collapses a panel the user opened.
        _alert_exp_key = f"_alert_expanded_{contract}"
        if auto_expand and not st.session_state.get(_alert_exp_key, False):
            st.session_state[_alert_exp_key] = True
        with st.expander(title,
                          expanded=st.session_state.get(_alert_exp_key, bool(auto_expand)),
                          key=_alert_exp_key):

            # ── v79 FIX: CLOSED-alert guard ─────────────────────────────────────
            # Bug: once Guardian Authority Mode auto-executes an exit, the guardian
            # thread calls self._stop_event.set() and stops — correctly. BUT its
            # last_snapshot (Survival/Health/Action/etc, computed on its FINAL tick
            # right before stopping) stays in memory, and gm.get_guardian_status()
            # keeps returning that frozen snapshot forever. The code below this
            # guard renders that snapshot completely unconditionally — it never
            # checked whether the alert itself had already moved to CLOSED. Result:
            # the bottom alert TABLE correctly showed Status=CLOSED (it reads
            # alert["Status"] directly), while the TPC card right above it kept
            # showing "live" Survival/Health/TRAIL_SL/Authority-Mode-ACTIVE forever
            # — a frozen ghost of the trade's last tick, not a live trade.
            # Fix: once Status == CLOSED, show a compact closed summary and skip
            # all the live-monitoring widgets (TPE banner, Net Edge, TACE gates,
            # Price/Vol/OI/Delta/Gamma breakdown, Decay/Energy, Authority toggle).
            if status == "CLOSED":
                _close_pnl_pct = pnl_pct
                _close_icon = "🟢" if _close_pnl_pct >= 0 else "🔴"
                st.info(
                    f"**Trade CLOSED** — {_close_icon} {_close_pnl_pct:+.2f}% "
                    f"(Entry ₹{entry_p:,.2f} → Exit ₹{curr_p:,.2f})  \n"
                    f"Closed via: **{alert.get('Guardian Action','Manual/SL/Target')}**  \n"
                    f"{alert.get('Guardian Reason','')}"
                )
                continue

            # ── TRADE PROTECTION ENGINE BANNER ────────────────────────────────
            if tpe_result:
                reason = tpe_result.get("reason","")
                new_sl = tpe_result.get("new_sl")
                if t_act == "EXIT_PROFIT":
                    st.error(
                        f"🔴 **TRADE PROTECTION — LOCK IN PROFIT**  \n"
                        f"Price ₹{curr_p:,.2f} is **+{pnl_pct:.1f}%** above entry ₹{entry_p:,.2f}. "
                        f"Survival **{surv:.0f}/100** — story changing.  \n"
                        f"**Exit now before green turns red.**"
                    )
                elif t_act == "EXIT_EVEN":
                    st.error(
                        f"🔴 **TRADE PROTECTION — EXIT AT BREAK-EVEN**  \n"
                        f"Price ₹{curr_p:,.2f} near entry ({pnl_pct:+.1f}%). "
                        f"Survival **{surv:.0f}/100** critical.  \n"
                        f"**Exit now. Do not let it become a loss.**"
                    )
                elif t_act == "EXIT_LOSS":
                    st.error(
                        f"🔴 **TRADE PROTECTION — CUT LOSS EARLY**  \n"
                        f"Price {pnl_pct:.1f}% below entry. Survival {surv:.0f}/100.  \n"
                        f"Exiting ₹{curr_p:,.2f} now is better than waiting for SL ₹{alert.get('Stop Loss',0):,.2f}."
                    )
                elif t_act == "TRAIL_SL":
                    st.warning(
                        f"🟠 **TRAIL YOUR STOP LOSS**  \n"
                        f"+{pnl_pct:.1f}% profit. Move SL to ₹{new_sl:,.2f} to protect gain." if new_sl else
                        f"🟠 Trail SL above entry — {pnl_pct:+.1f}% profit, survival {surv:.0f}/100."
                    )
                elif t_act == "MONITOR" and near_e:
                    st.warning(
                        f"🟡 **MONITOR** — Price near entry ({pnl_pct:+.1f}%). "
                        f"Survival {surv:.0f}/100 — health may support recovery. Watch next 2 candles."
                    )
                else:
                    _c = "#34d399" if surv >= 65 else "#f59e0b"
                    st.markdown(
                        f'<div style="background:{_c}22;border:1px solid {_c};border-radius:5px;'
                        f'padding:5px 10px;font-size:0.75rem;color:{_c};margin-bottom:5px">'
                        f'{s_icon} <b>{t_act}</b> — Survival {surv:.0f}/100 — {reason[:100]}'
                        f'</div>', unsafe_allow_html=True
                    )

                pc1,pc2,pc3,pc4 = st.columns(4)
                pc1.metric("Survival",    f"{s_icon} {surv:.0f}/100")
                pc2.metric("P&L vs Entry",f"{'+' if pnl_pct>=0 else ''}{pnl_pct:.1f}%",
                           delta="Profit ✅" if in_p else ("Near Entry ⚠" if near_e else "Loss ❌"))
                pc3.metric("Health",      f"{h_icon} {h_val}/100")
                pc4.metric("Action",      t_act)

            # ── Trade Guardian Bot — auto-ensure always running ───────────
            if GUARDIAN_AVAILABLE:
                try:
                    gm = get_or_create_manager()
                    if gm and not gm.get_guardian_status(contract):
                        _opp_ar = (contract[:-2]+"PE" if contract.upper().endswith("CE")
                                   else contract[:-2]+"CE")
                        gm.start_guardian(
                            contract               = contract,
                            entry_price            = _safe_float(alert.get("Entry", 0)),
                            entry_snapshot         = alert.get("Entry Snapshot", {}),
                            strategy               = alert.get("Strategy", ""),
                            lots                   = int(alert.get("_lots", 1)),
                            lot_size               = int(alert.get("_lot_size", api_helper.NIFTY_LOT_SIZE)),
                            opposite_contract      = _opp_ar,
                            target_price           = _safe_float(alert.get("Target", 0)),
                            partial_booking_enabled= bool(st.session_state.get("_partial_booking_enabled", True)),
                            partial_booking_pct    = int(st.session_state.get("_partial_booking_pct", 50)),
                            authority_mode    = bool(st.session_state.get("_authority_mode_global", False)),
                            manual_override   = (st.session_state.get("_authority_trade_overrides", {}) or {}).get(contract),
                            restored_authority_state = _authority_restored_trade_state(contract),
                        )
                        st.session_state.guardian_manager = gm
                except Exception as _e1227:
                    _log_exc("dash.st.session_state.guardian_mana", _e1227)

            if GUARDIAN_AVAILABLE:
                try:
                    gm = (get_or_create_manager() if GUARDIAN_AVAILABLE else
                          st.session_state.get("guardian_manager"))
                    gs = gm.get_guardian_status(contract) if gm else None
                    # ── Self-healing: if alert has no guardian, start it now ──
                    if gs is None:
                        try:
                            _opp_sh = (contract[:-2]+"PE" if contract.upper().endswith("CE")
                                       else contract[:-2]+"CE")
                            gm.start_guardian(
                                contract          = contract,
                                entry_price       = entry_p,
                                entry_snapshot    = alert.get("Entry Snapshot", {}),
                                strategy          = alert.get("Strategy", ""),
                                # v79 FIX: was hardcoded lots=1, lot_size=75
                                lots              = int(alert.get("_lots", 1) or 1),
                                lot_size          = int(alert.get("_lot_size", api_helper.NIFTY_LOT_SIZE) or api_helper.NIFTY_LOT_SIZE),
                                opposite_contract = _opp_sh,
                                # v84 FIX: was missing — same partial-booking bug
                                target_price            = _safe_float(alert.get("Target", 0)),
                                partial_booking_enabled = bool(st.session_state.get("_partial_booking_enabled", True)),
                                partial_booking_pct     = int(st.session_state.get("_partial_booking_pct", 50)),
                                authority_mode     = bool(st.session_state.get("_authority_mode_global", False)),
                                manual_override    = (st.session_state.get("_authority_trade_overrides", {}) or {}).get(contract),
                                restored_authority_state = _authority_restored_trade_state(contract),
                            )
                            gs = gm.get_guardian_status(contract)
                        except Exception:
                            pass
                    if gs:
                        g_action  = alert.get("Guardian Action", "")
                        g_reason  = alert.get("Guardian Reason", "")
                        last_chk  = alert.get("Last Guardian Check", "—")
                        if g_action in ("EXIT_PROFIT","EXIT_EVEN","EXIT_LOSS","EXIT_THESIS","EXIT_DECAY"):
                            st.error(
                                f"\U0001f916 **GUARDIAN BOT — {g_action}**  \n"
                                f"{g_reason[:120]}  \nLast check: {last_chk}"
                            )
                        # ── Guardian details panel — PERSISTENT TOGGLE ──────────
                        # Replaces st.expander which collapses on every st.rerun().
                        # User clicks button to show/hide; state survives page refresh.
                        _gp_key = f"guardian_panel_open_{contract}"
                        if _gp_key not in st.session_state:
                            st.session_state[_gp_key] = False

                        _gp_label = (
                            f"🛡 Guardian {'▲ Hide' if st.session_state[_gp_key] else '▼ Show'} "
                            f"| Health {gs['health']}/100 "
                            f"| Adv {gs['advantage']:+d}"
                        )
                        if st.button(_gp_label, key=f"gp_toggle_{_btn_key_base}",
                                     width='stretch'):
                            st.session_state[_gp_key] = not st.session_state[_gp_key]
                            try:
                                _safe_rerun()
                            except RuntimeError as _re:
                                if "closed" not in str(_re).lower():
                                    raise

                        if st.session_state[_gp_key]:
                            gc1,gc2,gc3,gc4 = st.columns(4)
                            gc1.metric("Survival",  f"{gs['survival']:.0f}/100")
                            gc2.metric("PE Threat",  f"{gs['pe_threat']}/100")
                            gc3.metric("Bull Army",  f"{gs['bull_army']}/100")
                            gc4.metric("Bear Army",  f"{gs['bear_army']}/100")
                            _auth_decision_gp = gs.get("individual_authority_decision", {}) or {}
                            _auth_mode_gp = str(gs.get("effective_authority_mode", gs.get("configured_authority_mode", "ADVISORY")) or "ADVISORY")
                            _auth_state_gp = str(gs.get("authority_state", "UNKNOWN") or "UNKNOWN")
                            _auth_action_gp = str(_auth_decision_gp.get("action", "MONITOR") or "MONITOR")
                            _auth_confirm_gp = str(_auth_decision_gp.get("confirmation_state", "N/A") or "N/A")
                            _auth_reason_gp = str(_auth_decision_gp.get("reason", "") or "")
                            _auth_grace_gp = float(_auth_decision_gp.get("grace_remaining_sec", 0.0) or 0.0)
                            _auth_conf_age_gp = float(_auth_decision_gp.get("confirmation_age_sec", 0.0) or 0.0)
                            _auth_max_pnl_gp = float(_auth_decision_gp.get("max_pnl_pct", gs.get("max_pnl_pct", 0.0)) or 0.0)
                            _auth_drawdown_gp = float(_auth_decision_gp.get("drawdown_from_peak_pct", gs.get("drawdown_from_peak_pct", 0.0)) or 0.0)
                            ga1,ga2,ga3,ga4 = st.columns(4)
                            ga1.metric("Authority", _auth_mode_gp)
                            ga2.metric("Auth State", _auth_state_gp)
                            ga3.metric("Auth Action", _auth_action_gp)
                            ga4.metric("Risk / Confirm", f"{int(gs.get('authority_risk_score', 0) or 0)} / {_auth_confirm_gp[:10]}")
                            gb1,gb2,gb3,gb4 = st.columns(4)
                            gb1.metric("Grace Remaining", f"{_auth_grace_gp:.0f}s")
                            gb2.metric("Confirmation Age", f"{_auth_conf_age_gp:.0f}s")
                            gb3.metric("Max P&L", f"{_auth_max_pnl_gp:+.2f}%")
                            gb4.metric("Peak Drawdown", f"{_auth_drawdown_gp:.2f}%")
                            if _auth_reason_gp:
                                st.caption(f"Authority reason: {_auth_reason_gp[:220]}")
                            charges_be = gs.get("charges_be", 0)
                            if charges_be > 0:
                                pnl_at_be = (charges_be - entry_p) / entry_p * 100
                                c_color = "#34d399" if pnl_at_be >= 0 else "#f87171"
                                st.markdown(
                                    f'<div style="background:#0d1117;border:1px solid #21262d;'
                                    f'border-radius:4px;padding:5px 8px;font-size:0.72rem;color:#8b949e">'
                                    f'\U0001f4b0 <b style="color:{c_color}">Charges break-even: '
                                    f'\u20b9{charges_be:.2f}</b> (+{pnl_at_be:.2f}% above entry) '
                                    f'— SL below this = net loss after brokerage+STT+GST</div>',
                                    unsafe_allow_html=True
                                )
                            # v79 FIX: Authority Mode toggle REMOVED from here.
                            # It used to live ONLY in this sub-panel, with key
                            # f"auth_mode_{contract}". A later change surfaced a
                            # SECOND toggle directly in the main TPC card using
                            # the SAME key string for the same contract —
                            # Streamlit does not allow two widgets sharing one
                            # key in the same render pass; whenever this panel
                            # AND the main card both rendered, the duplicate key
                            # crashed this part of the page. Single source of
                            # truth is now the main TPC panel toggle below this
                            # alert's title; this sub-panel just reflects state.
                            gm_bot = gm._guardians.get(contract)
                            if gm_bot and gm_bot.authority_mode:
                                st.warning("⚡ Authority Mode ACTIVE — Guardian will auto-execute exits "
                                           "(toggle is in the main alert card above)")

                            _decay_s = gs.get("decay_score", 0)
                            _decay_l = gs.get("decay_label", "Healthy")
                            _decay_c = "#34d399" if _decay_s < 35 else "#f59e0b" if _decay_s < 55 else "#f87171"
                            st.markdown(
                                f'<div style="font-size:0.72rem;color:{_decay_c};margin:3px 0">'
                                f'💀 <b>Early Decay Detector:</b> {_decay_s}/100 — {_decay_l}'
                                f'{"  ⚠ EXIT SIGNAL" if gs.get("decay_exit") else ""}'
                                f'</div>',
                                unsafe_allow_html=True
                            )

                            # Show price source / staleness warning
                            _psrc = gs.get("live_price", 0)
                            _psrc_str = alert.get("Price Source", "—")
                            if "STALE" in str(_psrc_str) or "FROZEN" in str(_psrc_str):
                                st.warning(f"⚠️ Price source: **{_psrc_str}** — Guardian paused. Check API session.")
                            else:
                                st.caption(f"Price source: {_psrc_str} | ₹{_psrc:.2f}")

                            history = gm.get_health_history(contract, last_n=10)
                            if len(history) >= 3:
                                hist_vals = [h.survival for h in history]
                                trend_s = "\u2191" if hist_vals[-1]>hist_vals[0] else "\u2193" if hist_vals[-1]<hist_vals[0] else "\u2192"
                                hist_str = " \u2192 ".join([f"{v:.0f}" for v in hist_vals])
                                h_col = "#34d399" if hist_vals[-1]>=65 else "#f59e0b" if hist_vals[-1]>=45 else "#f87171"
                                st.markdown(f'<p style="font-size:0.7rem;color:{h_col}">Survival {trend_s}: {hist_str}</p>', unsafe_allow_html=True)

                            # ── Trade Timeline ──────────────────────────────
                            # Built from the SAME health_history Guardian already
                            # records every cycle — no new tracking needed. Only
                            # shows entries where something actually changed
                            # (health bucket, action, or decay label crossed a
                            # line) instead of dumping every 1-second snapshot,
                            # so a 20-minute trade reads as a handful of real
                            # events rather than 1200 near-identical rows.
                            full_history = gm.get_health_history(contract, last_n=300)
                            if full_history:
                                with st.expander("🕒 Trade Timeline", expanded=False):
                                    def _bucket(h):
                                        return "high" if h >= 65 else "mid" if h >= 45 else "low"
                                    _tl_rows = []
                                    _tl_rows.append((
                                        alert.get("Arrival Time", "—"), "📍",
                                        f"Entry approved — ₹{_safe_float(alert.get('Entry'), 0.0):.2f} | "
                                        f"Strategy {alert.get('Strategy','?')}"
                                    ))
                                    _prev_bucket, _prev_action, _prev_decay = None, None, None
                                    for h in full_history:
                                        _b = _bucket(h.health)
                                        _changed = (
                                            _b != _prev_bucket or
                                            h.action != _prev_action or
                                            h.decay_label != _prev_decay
                                        )
                                        if _changed:
                                            _icon = ("🟢" if _b=="high" else "🟡" if _b=="mid" else "🔴")
                                            _tl_rows.append((
                                                h.timestamp.strftime("%H:%M:%S"), _icon,
                                                f"Health {h.health}/100 | Survival {h.survival:.0f}/100 | "
                                                f"{h.action} — {h.reason[:90]}" +
                                                (f" | Decay: {h.decay_label}" if h.decay_label != "Healthy" else "")
                                            ))
                                        _prev_bucket, _prev_action, _prev_decay = _b, h.action, h.decay_label
                                    if alert.get("Status") == "CLOSED":
                                        _tl_rows.append((
                                            alert.get("Last Update","—"), "🏁",
                                            f"Closed — {alert.get('Exit Reason','')} | "
                                            f"P&L {alert.get('Profit %','—')}"
                                        ))
                                    for _ts, _ic, _txt in _tl_rows:
                                        st.markdown(
                                            f'<div style="font-size:0.72rem;padding:2px 0;border-left:2px solid #30363d;'
                                            f'padding-left:8px;margin-bottom:2px">'
                                            f'<b style="color:#8b949e">{_ts}</b> {_ic} {_txt}</div>',
                                            unsafe_allow_html=True
                                        )
                except Exception:
                    pass

            # ── Net Edge (CE Strength − PE Threat) ───────────────────────────
            if df_alert is not None and not df_alert.empty:
                try:
                    from market_intelligence import calculate_net_edge
                    opp_contract_ne = contract[:-2]+"PE" if contract.upper().endswith("CE") else contract[:-2]+"CE"
                    df_opp_ne = api_helper.get_data_from_db(opp_contract_ne, "5m")
                    if df_opp_ne is not None and not df_opp_ne.empty:
                        _ct_ne = "CE" if contract.upper().endswith("CE") else "PE"
                        ne_res = calculate_net_edge(df_alert, df_opp_ne, _ct_ne)
                        ne_val = ne_res["net_edge"]
                        ne_col = "#34d399" if ne_val>=30 else "#f59e0b" if ne_val>=20 else "#f87171"
                        st.markdown(
                            f'<div style="background:{ne_col}22;border:1px solid {ne_col};'
                            f'border-radius:5px;padding:5px 10px;font-size:0.75rem;color:{ne_col};'
                            f'margin-bottom:5px">'
                            f'📊 <b>Net Edge:</b> {ne_res["ce_strength"]} (CE) − {ne_res["pe_threat"]} (PE) = '
                            f'<b>{ne_val:+.0f}</b> — {ne_res["verdict"]} '
                            f'{"✅ Trade" if ne_res["trade_allowed"] else "❌ PE Side Dominant"}'
                            f'</div>',
                            unsafe_allow_html=True
                        )
                except Exception:
                    pass

            # ── TACE Gate Results ─────────────────────────────────────────────
            # Shows exactly which gates allowed this trade to fire.
            # Every alert in the system has passed ALL TACE gates.
            entry_cond = alert.get("Entry Conditions","")
            eb = alert.get("Entry Bull Score", 0)
            ec = alert.get("Entry Confidence", 0)
            ec_tier = alert.get("Entry Conf Tier","—")

            if eb or ec:
                st.markdown("**🔐 TACE — Trade Admission Gates (all passed at entry):**")
                tc1,tc2,tc3,tc4 = st.columns(4)
                bs_col = "#34d399" if eb >= 70 else "#f87171"
                cf_col = "#34d399" if ec >= 70 else "#f87171"
                tc1.markdown(
                    f'<div style="background:{bs_col}22;border:1px solid {bs_col};border-radius:4px;'
                    f'padding:3px 8px;text-align:center"><span style="font-size:0.6rem;color:{bs_col}">'
                    f'BULL SCORE</span><br><b style="font-size:0.95rem;color:{bs_col}">{eb}/100</b></div>',
                    unsafe_allow_html=True
                )
                tc2.markdown(
                    f'<div style="background:{cf_col}22;border:1px solid {cf_col};border-radius:4px;'
                    f'padding:3px 8px;text-align:center"><span style="font-size:0.6rem;color:{cf_col}">'
                    f'CONFIDENCE</span><br><b style="font-size:0.95rem;color:{cf_col}">{ec}/100 [{ec_tier[:6]}]</b></div>',
                    unsafe_allow_html=True
                )
                # Live TACE re-check on current data
                if df_alert is not None and not df_alert.empty:
                    try:
                        from market_intelligence import run_tace
                        tace_now = run_tace(df_alert, option_type=ct)
                        tn_col  = "#34d399" if tace_now["approved"] else "#f87171"
                        tn_bull = tace_now.get("bull_score", 0)
                        tn_conf = tace_now.get("confidence", 0)
                        tc3.markdown(
                            f'<div style="background:{tn_col}22;border:1px solid {tn_col};border-radius:4px;'
                            f'padding:3px 8px;text-align:center"><span style="font-size:0.6rem;color:{tn_col}">'
                            f'TACE NOW</span><br><b style="font-size:0.85rem;color:{tn_col}">'
                            f'{"✅" if tace_now["approved"] else "❌"} BS={tn_bull} Conf={tn_conf}</b></div>',
                            unsafe_allow_html=True
                        )
                    except Exception:
                        pass
                volume_ratio = _safe_float(alert.get("Volume Ratio"), 0.0)
                tc4.metric("Vol @ Entry", f"{volume_ratio:.1f}×")
                with tc4.popover("Volume thresholds"):
                    st.caption("`Vol @ Entry` is frozen at trade entry.")
                    st.caption("Current volume is evaluated separately in the live Guardian factors.")
                    st.caption("Current volume guide:")
                    st.caption("`>= 1.30x` strong")
                    st.caption("`1.00x - 1.29x` above avg")
                    st.caption("`0.80x - 0.99x` normal")
                    st.caption("`0.65x - 0.79x` below avg")
                    st.caption("`< 0.65x` very weak")

            if entry_cond:
                st.markdown(
                    f'<div style="background:#0d1117;border:1px solid #21262d;border-radius:4px;'
                    f'padding:5px 8px;font-size:0.68rem;color:#8b949e;margin-bottom:5px">'
                    f'{entry_cond}</div>', unsafe_allow_html=True
                )

            # ── TMIS health factors ────────────────────────────────────────────
            if tmis_result:
                n = tmis_result["narrative"]
                h_col = "#34d399" if h_val>=70 else "#f59e0b" if h_val>=45 else "#f87171"
                st.markdown(
                    f'<div style="background:#21262d;border-radius:3px;height:5px;margin:5px 0">'
                    f'<div style="width:{h_val}%;background:{h_col};height:5px;border-radius:3px"></div></div>',
                    unsafe_allow_html=True
                )
                factors = tmis_result["health"].get("factors", {})
                if factors:
                    fc = st.columns(len(factors))
                    for fi,(fname,fdata) in enumerate(factors.items()):
                        icon = "❌" if fdata.get("failing") else "✅"
                        fc[fi].metric(fname, f"{icon} {fdata.get('points',0)}/20",
                                      fdata.get("status","")[:22])
                for s in n.get("current_status",[])[:4]:
                    c = "#f87171" if "❌" in s else "#f59e0b" if "⚠" in s else "#34d399"
                    st.markdown(f'<p style="margin:1px 0;font-size:0.7rem;color:{c}">{s}</p>',
                                unsafe_allow_html=True)

            # ── Momentum Decay + Trend Energy ─────────────────────────────────
            if df_alert is not None and not df_alert.empty:
                try:
                    from market_intelligence import calculate_momentum_decay, calculate_trend_energy
                    _md = calculate_momentum_decay(df_alert)
                    _te = calculate_trend_energy(df_alert)
                    dc, te_v = _md.get("decay_score",0), _te.get("energy",50)
                    dc_c = "#34d399" if dc<35 else "#f59e0b" if dc<55 else "#f87171"
                    te_c = "#34d399" if te_v>=60 else "#f59e0b" if te_v>=40 else "#f87171"
                    st.markdown(
                        f'<div style="background:#0d1117;border:1px solid #21262d;border-radius:4px;'
                        f'padding:4px 8px;font-size:0.68rem;display:flex;gap:16px;margin-top:4px">'
                        f'<span>💀 Decay: <b style="color:{dc_c}">{dc}/100 {_md.get("label","")}</b></span>'
                        f'<span>⚡ Energy: <b style="color:{te_c}">{te_v}/100 {_te.get("label","")}</b></span>'
                        f'</div>', unsafe_allow_html=True
                    )
                except Exception:
                    pass

            # ── Guardian Authority Mode — surfaced in main TPC view (v75) ─────
            # This existed in the codebase (trade_guardian.py self.authority_mode)
            # since early versions, but the toggle itself was only ever rendered
            # inside the SEPARATE "🛡 Guardian Show/Hide" panel (a few hundred
            # lines above), which requires an extra click to reveal. It was not
            # missing from the engine — it was just not visible in this main
            # always-on Trade Protection Engine card. Surfaced here directly.
            #
            # Purpose: by default Guardian is ADVISORY ONLY — every CHECK_INTERVAL
            # it computes Health / PE Threat / Thesis Integrity / Battlefield
            # Advantage and pushes a RECOMMENDED action (EXIT_PROFIT / EXIT_EVEN /
            # EXIT_LOSS / TRAIL_SL) to an action queue, but a human (or the main
            # loop) still has to act on it. Authority Mode flips this: when ON,
            # Guardian EXECUTES the SELL order itself, the instant any of these
            # fire — Health<40, PE Threat>70, Thesis Integrity<50, or Battlefield
            # Advantage<10 — without waiting for the dashboard to be open or a
            # human to click Manual Exit. It exists for protecting a position
            # when you can't watch the screen continuously.
            try:
                if GUARDIAN_AVAILABLE:
                    _gm_main = (get_or_create_manager() if GUARDIAN_AVAILABLE else
                                st.session_state.get("guardian_manager"))
                    _gm_bot_main = _gm_main._guardians.get(contract) if _gm_main else None
                    if _gm_bot_main:
                        _gs_main = _gm_main.get_guardian_status(contract) if hasattr(_gm_main, "get_guardian_status") else None
                        _auth_key_main = f"auth_mode_main_{contract}"
                        _mode_options = [
                            IndividualAuthorityMode.INHERIT_GLOBAL.value,
                            IndividualAuthorityMode.ADVISORY.value,
                            IndividualAuthorityMode.PROTECTION_ONLY.value,
                            IndividualAuthorityMode.FULL_AUTHORITY.value,
                            IndividualAuthorityMode.MANUAL_HOLD.value,
                        ]
                        _selected_mode = str(
                            (_gs_main or {}).get("manual_authority_override")
                            or (_gs_main or {}).get("configured_authority_mode")
                            or IndividualAuthorityMode.INHERIT_GLOBAL.value
                        )
                        if _selected_mode not in _mode_options:
                            _selected_mode = IndividualAuthorityMode.INHERIT_GLOBAL.value
                        _override_mode = st.selectbox(
                            "Individual Authority Mode",
                            options=_mode_options,
                            index=_mode_options.index(_selected_mode),
                            key=_auth_key_main,
                            help=(
                                "INHERIT_GLOBAL follows the portfolio supervisor. ADVISORY never auto-executes. "
                                "PROTECTION_ONLY allows protective exits only. FULL_AUTHORITY allows full guardian exits. "
                                "MANUAL_HOLD blocks ordinary authority exits unless a hard emergency safety rule applies."
                            ),
                        )
                        st.session_state.setdefault("_authority_trade_overrides", {})
                        st.session_state["_authority_trade_overrides"][contract] = _override_mode
                        _individual_control_map = dict((get_authority_runtime_state().get("mode_control", {}) or {}).get("individual", {}) or {})
                        _individual_control_view = dict(_individual_control_map.get(contract, {}) or {})
                        _previous_requested_mode = str(_individual_control_view.get("requested_mode", _selected_mode) or _selected_mode)
                        _individual_request = None
                        if _previous_requested_mode != _override_mode:
                            _individual_request = record_authority_mode_request(
                                scope="INDIVIDUAL",
                                requested_mode=_override_mode,
                                old_mode=str(_individual_control_view.get("effective_mode", _previous_requested_mode) or _previous_requested_mode),
                                trade_id=contract,
                                ui_session_id=_ui_session_id(),
                            )
                            _log(
                                f"[AuthorityModeRequest] request_id={_individual_request['request_id']} scope=INDIVIDUAL trade_id={contract} "
                                f"old_mode={_individual_request['old_mode']} requested_mode={_override_mode} "
                                f"ui_session_id={_individual_request['ui_session_id']} requested_at={_individual_request['requested_at']}"
                            )
                        _gm_main.set_individual_authority_mode(contract, _override_mode, request=_individual_request)
                        update_authority_runtime_state(
                            global_mode=st.session_state.get("_global_authority_mode", GlobalAuthorityMode.SELECTIVE.value),
                            global_state=st.session_state.get("_global_authority_state", GlobalAuthorityState.NORMAL.value),
                            shadow_mode=bool(st.session_state.get("_global_authority_shadow_mode", False)),
                            legacy_guardian_auto_execute=bool(st.session_state.get("_authority_mode_global", False)),
                            individual_overrides=st.session_state.get("_authority_trade_overrides", {}),
                        )
                        _gs_main = _gm_main.get_guardian_status(contract) if hasattr(_gm_main, "get_guardian_status") else _gs_main
                        if _gs_main:
                            _auth_decision_main = _gs_main.get("individual_authority_decision", {}) or {}
                            _auth_action_main = str(_auth_decision_main.get("action", "MONITOR") or "MONITOR")
                            _auth_reason_main = str(_auth_decision_main.get("reason", "") or "")
                            _auth_state_main = str(_gs_main.get("authority_state", "UNKNOWN") or "UNKNOWN")
                            _auth_mode_main = str(_gs_main.get("effective_authority_mode", _gs_main.get("configured_authority_mode", "ADVISORY")) or "ADVISORY")
                            _auth_cfg_main = str(_gs_main.get("configured_authority_mode", "INHERIT_GLOBAL") or "INHERIT_GLOBAL")
                            _auth_global_mode_main = str(_gs_main.get("global_authority_mode", st.session_state.get("_global_authority_mode", "SELECTIVE")) or "SELECTIVE")
                            _auth_global_state_main = str(_gs_main.get("global_authority_state", st.session_state.get("_global_authority_state", "NORMAL")) or "NORMAL")
                            _auth_risk_main = _gs_main.get("authority_risk_score", 0)
                            _auth_grace_main = float(_auth_decision_main.get("grace_remaining_sec", 0.0) or 0.0)
                            _auth_conf_age_main = float(_auth_decision_main.get("confirmation_age_sec", 0.0) or 0.0)
                            _auth_max_pnl_main = float(_auth_decision_main.get("max_pnl_pct", _gs_main.get("max_pnl_pct", 0.0)) or 0.0)
                            _auth_drawdown_main = float(_auth_decision_main.get("drawdown_from_peak_pct", _gs_main.get("drawdown_from_peak_pct", 0.0)) or 0.0)
                            st.caption(
                                f"Configured: {_auth_cfg_main} | Effective: {_auth_mode_main} | "
                                f"Global: {_auth_global_mode_main}/{_auth_global_state_main} | "
                                f"State: {_auth_state_main} | Action: {_auth_action_main} | Risk: {_auth_risk_main} | "
                                f"Grace: {_auth_grace_main:.0f}s | Confirm: {_auth_conf_age_main:.0f}s | "
                                f"MaxP&L: {_auth_max_pnl_main:+.2f}% | PeakDD: {_auth_drawdown_main:.2f}%"
                            )
                            _individual_control_live = dict(((get_authority_runtime_state().get("mode_control", {}) or {}).get("individual", {}) or {}).get(contract, {}) or {})
                            if _individual_control_live:
                                st.caption(
                                    f"Requested: {_individual_control_live.get('requested_mode', '-')} | "
                                    f"Applied: {_individual_control_live.get('configured_mode', '-')} | "
                                    f"Effective: {_individual_control_live.get('effective_mode', '-')} | "
                                    f"ACK: {_individual_control_live.get('ack_status', 'UNKNOWN')} | "
                                    f"ACK Time: {_individual_control_live.get('ack_time', '-')}"
                                )
                            if _auth_reason_main:
                                st.markdown(
                                    f"<div style='font-size:0.70rem;color:#8b949e;margin-top:-0.2rem;margin-bottom:0.35rem'>"
                                    f"Authority reason: {_auth_reason_main[:180]}</div>",
                                    unsafe_allow_html=True,
                                )
                        if _auth_mode_main in {
                            IndividualAuthorityMode.PROTECTION_ONLY.value,
                            IndividualAuthorityMode.FULL_AUTHORITY.value,
                        }:
                            st.warning(f"⚡ Effective individual authority: {_auth_mode_main}")
            except Exception:
                pass

            # ── Action buttons row: Bot Analysis | AI Analysis | Manual Exit ──
            _btn_key_base = f"{hash(contract + status) % 99999}"
            _bcol1, _bcol2, _bcol3 = st.columns([1, 1, 1])

            # Bot Analysis (placeholder / guardian summary)
            with _bcol1:
                if st.button("🤖 Bot Analysis", key=f"bot_{_btn_key_base}"):
                    # Use module-level singleton — guaranteed to be the SAME instance
                    # where start_guardian() was called. session_state may differ.
                    _gs_gm = None
                    if GUARDIAN_AVAILABLE:
                        try:
                            _gs_gm = get_or_create_manager()
                        except Exception:
                            _gs_gm = st.session_state.get("guardian_manager")
                    gs = _gs_gm.get_guardian_status(contract) if _gs_gm else None

                    # Auto-restart guardian if it died or was never started
                    if gs is None and _gs_gm is not None:
                        try:
                            _entry_p_gs = _safe_float(alert.get("Entry", 0))
                            _snap_gs    = alert.get("Entry Snapshot", {})
                            _opp_gs     = (contract[:-2]+"PE" if contract.upper().endswith("CE")
                                          else contract[:-2]+"CE")
                            _gs_gm.start_guardian(
                                contract=contract, entry_price=_entry_p_gs,
                                entry_snapshot=_snap_gs, strategy=alert.get("Strategy",""),
                                # v79 FIX: was hardcoded lots=1, lot_size=75
                                lots=int(alert.get("_lots", 1) or 1),
                                lot_size=int(alert.get("_lot_size", api_helper.NIFTY_LOT_SIZE) or api_helper.NIFTY_LOT_SIZE),
                                opposite_contract=_opp_gs,
                                # v84 FIX: was missing — same partial-booking bug
                                target_price=_safe_float(alert.get("Target", 0)),
                                partial_booking_enabled=bool(st.session_state.get("_partial_booking_enabled", True)),
                                partial_booking_pct=int(st.session_state.get("_partial_booking_pct", 50)),
                                authority_mode=bool(st.session_state.get("_authority_mode_global", False)),
                                manual_override=(st.session_state.get("_authority_trade_overrides", {}) or {}).get(contract),
                                restored_authority_state=_authority_restored_trade_state(contract),
                            )
                            gs = _gs_gm.get_guardian_status(contract)
                        except Exception as _e1492:
                            _log_exc("dash._gs_gm.start_guardian(", _e1492)

                    if gs:
                        _auth_decision_bot = gs.get("individual_authority_decision", {}) or {}
                        _health_display = f"{gs['health']}/100" if gs.get("health_valid", False) else f"{gs['health']} fallback"
                        _survival_display = f"{gs['survival']:.0f}/100" if gs.get("survival_valid", False) else f"{gs['survival']:.0f} fallback"
                        _degraded_metrics = list(gs.get("degraded_metrics", []) or [])
                        st.info(
                            f"**Guardian Status** | Health {_health_display} | "
                            f"Survival {_survival_display} | "
                            f"Bull Army {gs['bull_army']} vs Bear Army {gs['bear_army']} | "
                            f"Decay {gs['decay_score']}/100 ({gs['decay_label']}) | "
                            f"Authority {gs.get('effective_authority_mode', gs.get('configured_authority_mode', 'ADVISORY'))} / "
                            f"{gs.get('authority_state', 'UNKNOWN')} / "
                            f"{_auth_decision_bot.get('action', 'MONITOR')}"
                        )
                        if gs.get("risk_engine_degraded"):
                            st.warning(
                                "Guardian risk engine degraded: "
                                + (", ".join(_degraded_metrics) if _degraded_metrics else "metric validity unavailable")
                            )
                        if _auth_decision_bot.get("reason"):
                            st.caption(f"Authority reason: {str(_auth_decision_bot.get('reason'))[:220]}")
                    else:
                        st.warning("⚠️ Guardian restarting... click again in 5 seconds")

            # AI Analyst
            with _bcol2:
                if st.button("🧠 AI Analysis", key=f"ai_{_btn_key_base}"):
                    with st.spinner("Generating commentary..."):
                        try:
                            from market_intelligence import (generate_ai_commentary,
                                                              calculate_trend_energy,
                                                              calculate_momentum_decay)
                            _te_ai = calculate_trend_energy(df_alert) if df_alert is not None else {}
                            _md_ai = calculate_momentum_decay(df_alert) if df_alert is not None else {}
                            _n_ai  = tmis_result["narrative"] if tmis_result else {}
                            ai_txt = generate_ai_commentary(
                                tmis_result.get("health",{}) if tmis_result else {},
                                _te_ai, _md_ai, _n_ai,
                                alert.get("Entry Conditions",""),
                                api_key=st.session_state.get("_ai_api_key","")
                            )
                            st.info(f"🧠 **AI Analyst:** {ai_txt}")
                        except Exception as _ae:
                            st.caption(f"AI commentary: {_ae}")

            # Manual Exit — trader-initiated exit
            with _bcol3:
                _exit_key = f"manual_exit_{_btn_key_base}"
                _confirm_key = f"manual_exit_confirm_{_btn_key_base}"
                if not st.session_state.get(_confirm_key, False):
                    if st.button("🚪 Manual Exit", key=_exit_key,
                                 help="Manually close this trade at current market price"):
                        st.session_state[_confirm_key] = True
                        try:
                            _safe_rerun()
                        except RuntimeError as _re:
                            if "closed" not in str(_re).lower():
                                raise
                else:
                    # Confirmation step
                    st.warning("⚠️ Confirm manual exit?")
                    _cx1, _cx2 = st.columns(2)
                    with _cx1:
                        if st.button("✅ Yes, Exit Now", key=f"confirm_yes_{_btn_key_base}",
                                     type="primary"):
                            st.session_state[_confirm_key] = False
                            _trade_id_ui, _alert_id_ui = _authoritative_trade_ids(contract, alert)
                            _status, _message, _extra = _request_manual_exit(
                                {
                                    "contract": contract,
                                    "trade_id": _trade_id_ui,
                                    "alert_id": _alert_id_ui,
                                    "reason": "MANUAL_DESKTOP_EXIT",
                                    "requested_at": datetime.now().isoformat(timespec="seconds"),
                                },
                                request_id=f"desktop-manual-exit-{contract}",
                            )
                            if _status == "SUCCESS":
                                st.toast(f"🚪 Trade closed: {contract[-12:]}", icon="🚪")
                            else:
                                st.error(_extra.get("error") or _message)
                            try:
                                _safe_rerun()
                            except RuntimeError as _re:
                                if "closed" not in str(_re).lower():
                                    raise
                    with _cx2:
                        if st.button("❌ Cancel", key=f"confirm_no_{_btn_key_base}"):
                            st.session_state[_confirm_key] = False
                            try:
                                _safe_rerun()
                            except RuntimeError as _re:
                                if "closed" not in str(_re).lower():
                                    raise

            st.markdown("**🛡 Manual Stop Loss Raise**")
            _manual_sl_key = f"manual_sl_{_btn_key_base}"
            _sl_components_ui = _alert_sl_components(alert, contract)
            _current_sl_ui = _sl_components_ui["effective_sl"]
            _current_px_ui = _safe_float(alert.get("Current Price", entry_p))
            _msl_c1, _msl_c2 = st.columns([2, 1])
            with _msl_c1:
                _manual_sl_val = st.number_input(
                    "Raise SL to",
                    min_value=0.0,
                    value=float(max(_sl_components_ui["manual_sl"], _current_sl_ui) or 0.0),
                    step=0.05,
                    format="%.2f",
                    key=_manual_sl_key,
                    help="For BUY alerts: new SL must be above current SL and below current price."
                )
            with _msl_c2:
                if st.button("⬆ Raise SL", key=f"raise_sl_{_btn_key_base}",
                             help="Manually tighten stop loss for this alert."):
                    _new_sl_manual = round(float(_manual_sl_val or 0.0), 2)
                    _trade_id_ui, _alert_id_ui = _authoritative_trade_ids(contract, alert)
                    _status, _message, _extra = _request_manual_sl_raise(
                        {
                            "contract": contract,
                            "trade_id": _trade_id_ui,
                            "alert_id": _alert_id_ui,
                            "requested_sl": _new_sl_manual,
                            "requested_at": datetime.now().isoformat(timespec="seconds"),
                        },
                        request_id=f"desktop-manual-sl-{contract}",
                    )
                    if _status == "SUCCESS":
                        st.toast(
                            f"🛡 Manual SL ₹{_extra.get('manual_sl', _new_sl_manual):.2f} | Effective ₹{_extra.get('effective_value', _new_sl_manual):.2f}",
                            icon="🛡",
                        )
                    else:
                        st.warning(_extra.get("error") or _message)

            if tpe_result and tpe_result.get("should_exit"):
                st.error(f"⛔ **PROTECT CAPITAL — {t_act}** — {tpe_result.get('reason','')[:120]}")

    # Summary table
    _enriched_alerts = []
    for _a in st.session_state.open_live_alerts.values():
        _a2 = dict(_a)
        try:
            _ep  = float(_a2.get("Entry", 0) or 0)
            _cp  = float(_a2.get("Current Price", _ep) or _ep)
            _csl = float(_a2.get("Current Stop Loss", 0) or 0)
            _tgt = float(_a2.get("Target", 0) or 0)
            _a2["P&L %"] = f"{(_cp - _ep) / _ep * 100:+.2f}%" if _ep > 0 else "—"
            _a2["Price Source"] = _a2.get("Price Source", "—")
            _a2["Current Stop Loss"] = f"₹{_csl:.2f}" if _csl > 0 else "—"
            _a2["Target"]        = f"₹{_tgt:.2f}" if _tgt > 0 else "—"
            _a2["Current Price"] = f"₹{_cp:.2f}" if _cp > 0 else "—"
            _a2["Entry"]         = f"₹{_ep:.2f}" if _ep > 0 else "—"
        except Exception:
            pass
        _enriched_alerts.append(_a2)
    open_df = pd.DataFrame(_enriched_alerts)
    if not open_df.empty:
        # Build Guardian status column (RUNNING / RECOVERED / FAILED / NONE)
        for _a2 in _enriched_alerts:
            try:
                _ct = _a2.get("Contract","")
                _gm_st = (st.session_state.get("guardian_manager") or
                          (get_or_create_manager() if GUARDIAN_AVAILABLE else None))
                if _gm_st:
                    _gs = _gm_st.get_guardian_status(_ct)
                    if _gs:
                        _a2["Guardian"] = "🟢 RUNNING"
                    elif _a2.get("_recovered"):
                        _a2["Guardian"] = "🔄 RECOVERED"
                    else:
                        _a2["Guardian"] = "🔴 FAILED"
                else:
                    _a2["Guardian"] = "⚫ NONE"
            except Exception:
                _a2["Guardian"] = "⚫ NONE"

        show = [
            "Guardian","Contract","Status","Current Price","Price Source",
            "Entry","Current Stop Loss","Target",
            "P&L %","Last Update",
            "Strategy","Signal",
            "Entry Bull Score","Entry Confidence","Entry Conf Tier",
        ]
        disp = open_df[[c for c in show if c in open_df.columns]]
        disp.index += 1
        st.dataframe(disp, width="stretch", height=min(200, 40+35*len(disp)))



@st.fragment(run_every=2)
def _render_alert_log_fragment():
    """Render the closed-trade alert log without a full-page rerun."""
    n_alerts = len(st.session_state.get("live_alerts", []))
    st.markdown(f"### 📋 Alert Log — {n_alerts} trades")
    if st.session_state.get("live_alerts"):
        adf = pd.DataFrame(st.session_state.live_alerts)
        if "raw_time" in adf.columns:
            adf = adf.sort_values("raw_time", ascending=False)
        adf = adf.drop_duplicates(
            subset=["Contract", "Entry", "Exit Reason"],
            keep="first"
        ).reset_index(drop=True)
        adf.index += 1

        _show_cols = [
            "Time",
            "Contract",
            "Strategy",
            "Entry",
            "Stop Loss",
            "Exit",
            "Invested",
            "ROI %",
            "Profit (₹)",
            "Status",
            "Exit Reason",
            "Entry Bull Score",
            "Entry Confidence",
        ]
        _disp = adf[[c for c in _show_cols if c in adf.columns]]

        def _color_pnl(val):
            if isinstance(val, str) and val.startswith("+"):
                return "color: #34d399"
            if isinstance(val, str) and val.startswith("-"):
                return "color: #f87171"
            return ""

        try:
            styled = _disp.style.applymap(
                _color_pnl,
                subset=[col for col in ["ROI %", "Profit (₹)"] if col in _disp.columns]
            )
            st.dataframe(styled, width='stretch',
                         height=min(350, 40 + 36 * len(_disp)))
        except Exception:
            st.dataframe(_disp, width='stretch',
                         height=min(350, 40 + 36 * len(_disp)))
    else:
        st.info(
            "No trades closed yet. Alerts appear here when:\n"
            "• SL is hit\n• Guardian exits the trade\n• You click Manual Exit",
            icon="ℹ️"
        )


def _render_connection_status():
    cs = api_helper.get_connection_health_snapshot() if hasattr(api_helper, "get_connection_health_snapshot") else api_helper.get_connection_status()
    state = "connected" if bool(cs.get("session_valid")) else cs.get("state", "disconnected")
    version_meta = load_version_metadata()

    if state == "connected":
        css_cls, icon, title = "conn-ok",   "🟢", "CONNECTED"
    elif state == "connecting":
        css_cls, icon, title = "conn-wait", "🟡", "CONNECTING..."
    else:
        css_cls, icon, title = "conn-fail", "🔴", "OFFLINE"

    st.sidebar.markdown(
        f'<div class="conn-box {css_cls}">'
        f'<b>{icon} {title}</b><br>'
        f'<span style="opacity:0.85">{cs.get("message","")}</span>'
        f'</div>',
        unsafe_allow_html=True,
    )
    st.sidebar.caption(
        f"{version_meta.get('Application Version', 'V96d')} | "
        f"Desktop {version_meta.get('Desktop Build Version', '1.0.0')}"
    )

    with st.sidebar.expander("🔍 Connection Details", expanded=(state != "connected")):
        st.caption(f"**Client ID:** `{cs.get('client_id','(not set)')}`")
        st.caption(f"**API Key:**   `{cs.get('api_key','(not set)')}`")
        st.caption(f"**Packages:**  {'✅ OK' if cs.get('packages_ok') else '❌ missing'}")
        st.caption(f"**Last attempt:** {cs.get('last_attempt') or 'Never'}")
        st.caption(f"**Login time:**   {cs.get('login_time') or '—'}")
        st.caption(f"**Auth state:** {cs.get('auth_state', 'UNKNOWN')}")
        st.caption(f"**REST state:** {cs.get('rest_state', 'IDLE')} | circuit {'OPEN' if cs.get('rest_circuit_open') else 'CLOSED'}")
        st.caption(f"**History state:** {cs.get('history_state', 'IDLE')} | startup {cs.get('startup_phase', 'IDLE')}")

        st.caption(f"**Credential mode:** {cs.get('credential_mode', 'unknown')}")

        # Show which api_helper file is actually loaded
        loaded_from = getattr(api_helper, "_THIS_FILE", api_helper.__file__)
        st.caption(f"**api_helper path:**")
        st.code(loaded_from, language="text")

        if cs.get("error"):
            st.error(f"Error: {cs['error']}")
        if not cs.get("packages_ok"):
            st.code("pip install smartapi-python pyotp", language="bash")

        with st.form("broker_credentials_form", clear_on_submit=False):
            st.caption("Encrypted broker credentials are stored with Windows DPAPI.")
            _cred_status = api_helper.get_broker_credentials_status()
            _saved_client_masked = _cred_status.get("client_id_masked", "(not set)")
            st.caption(f"Saved Client ID: `{_saved_client_masked}`")
            _api_key_in = st.text_input("API Key", value="", type="password", key="broker_api_key_input")
            _client_id_in = st.text_input("Client ID", value="", key="broker_client_id_input")
            _pin_in = st.text_input("PIN", value="", type="password", key="broker_pin_input")
            _totp_in = st.text_input("TOTP Secret", value="", type="password", key="broker_totp_input")
            _save = st.form_submit_button("Save Secure Credentials", use_container_width=True)
            if _save:
                try:
                    api_helper.save_broker_credentials(_api_key_in, _client_id_in, _pin_in, _totp_in)
                    st.success("Encrypted broker credentials saved for the current Windows user.")
                except Exception as _cred_exc:
                    st.error(f"Failed to save broker credentials: {_cred_exc}")

        if st.button("Clear Secure Credentials", key="clear_secure_creds_btn", width='stretch'):
            try:
                api_helper.clear_broker_credentials()
                st.warning("Secure broker credentials cleared.")
            except Exception as _cred_clear_exc:
                st.error(f"Failed to clear broker credentials: {_cred_clear_exc}")

        col1, col2 = st.columns(2)
        if col1.button("🔌 Test Connection", key="test_conn_btn"):
            _run_connection_test()
        if col2.button("🔄 Force Reconnect", key="force_reconnect_btn"):
            _broker_result = api_helper.force_reconnect(source="dashboard", operation="sidebar_force_reconnect")
            with st.spinner("Reconnecting..."):
                val, src = _get_live_price_cache_first("NIFTY", max_ws_age=20.0, allow_rest=True)
                if val and val > 0:
                    st.success(f"{_broker_result.get('message', 'Authentication preserved.')} NIFTY: ₹{val:,.2f} ({src})")
                else:
                    st.error(_broker_result.get("message", "Reconnect check completed, but live price is unavailable."))
            try:
                _safe_rerun()
            except RuntimeError as _re:
                if "closed" not in str(_re).lower():
                    raise

        if st.button("🗂️ Refresh Token Map", key="refresh_tokens_btn", width='stretch',
                     help="Fixes 'Symbol token not found' (AB4046) by re-downloading Angel One scrip master"):
            with st.spinner("Refreshing token map from Angel One..."):
                ok = api_helper.refresh_nfo_tokens(force=True)
            st.success("✅ Token map refreshed — ATM options updated") if ok else st.error("❌ Refresh failed")
            try:
                _safe_rerun()
            except RuntimeError as _re:
                if "closed" not in str(_re).lower():
                    raise

    # Mini retry log inline
    logs = api_helper.get_retry_logs(8)
    if logs:
        with st.sidebar.expander("📋 Recent API Logs", expanded=False):
            for line in logs:
                color = "log-ok" if any(x in line for x in ["SUCCESS", "OK", "saved", "got "]) \
                        else "log-err" if any(x in line for x in ["Error", "FAILED", "Exception", "failed"]) \
                        else "log-warn"
                st.markdown(f'<div class="log-line {color}">{line}</div>', unsafe_allow_html=True)


def _run_connection_test():
    """Run a full connection test and show every step live in the UI."""
    st.session_state.conn_test_logs = []
    out = st.sidebar.empty()

    def _show(lines):
        out.markdown(
            "<div style='background:#0d1117;border:1px solid #21262d;border-radius:6px;padding:8px;font-size:0.72rem;font-family:JetBrains Mono,monospace;'>"
            + "".join(f"<div style='color:#8b949e;padding:1px 0'>{l}</div>" for l in lines)
            + "</div>",
            unsafe_allow_html=True,
        )

    try:
        steps = api_helper.run_broker_connection_diagnostic()
        _show(steps)
    except Exception as exc:
        steps = [f"Connection error: {exc}"]
        _show(steps)


# TOP TICKER BAR — compact HTML row (avoids column overflow / SENSEX cutoff)
# ─────────────────────────────────────────────────────────────────────────────
_ms_col = "#fbbf24" if "Open" in current_market_status else "#f87171"
_tickers_html = " ".join([
    f'<div style="display:inline-flex;flex-direction:column;align-items:center;' +
    f'background:#0d1117;border:1px solid #21262d;border-radius:6px;' +
    f'padding:4px 12px;margin-right:6px;min-width:120px">' +
    f'<span style="font-size:0.58rem;color:#6e7681;font-weight:600;text-transform:uppercase;' +
    f'letter-spacing:0.06em">{name}</span>' +
    f'<span style="font-size:0.82rem;font-weight:700;color:#e6edf3;font-family:JetBrains Mono,monospace">{val}</span>' +
    f'<span style="font-size:0.58rem;color:{_ms_col}">{current_market_status}</span></div>'
    for name, val in [
        # v84 FIX: same as the other ticker bar block — these were always
        # blank since BANKNIFTY/FINNIFTY/SENSEX are no longer fetched.
        ("NIFTY 50",    st.session_state.top_tickers.get("NIFTY",   "—")),
    ]
])
# ── Live ticker bar — fragment updates every 2s without page rebuild ─────────
_live_ticker_bar()


# ─────────────────────────────────────────────────────────────────────────────
# SIDEBAR
# ─────────────────────────────────────────────────────────────────────────────
st.sidebar.markdown("### ⚡ HFT PRO TERMINAL")

# ── API Connection Status (always visible at top) ────────────────────────────
_render_connection_status()
_process_mobile_control_requests()
st.sidebar.divider()

VALID_TIMEFRAMES = ["3m", "5m", "10m", "15m", "30m", "1H"]

# ── Trading Mode selector (Paper / Live) ─────────────────────────────────────
_trading_mode = st.sidebar.radio(
    "Trading Mode",
    ["🗒️ Paper Trading", "📊 Live Trading"],
    index=0 if st.session_state.get("trading_mode", "paper") == "paper" else 1,
    horizontal=True,
    help="Paper Trading: track trades locally, no broker orders (safe default). "
         "Live Trading: order execution on AngelOne — COMING SOON.",
    key="trading_mode_radio",
)
_new_mode = "paper" if "Paper" in _trading_mode else "live"
st.session_state["trading_mode"] = _new_mode
# Only sync to api_helper when mode actually CHANGED.
# Previously called unconditionally on every render → 15+ log lines per minute.
# api_helper._TRADING_MODE is the authoritative source across background threads.
try:
    if api_helper._TRADING_MODE != _new_mode:
        api_helper.set_trading_mode(_new_mode)
except Exception:
    pass

if _new_mode == "paper":
    st.sidebar.success("🗒️ Paper Trading — simulated P&L, no real orders sent", icon="📋")
else:
    st.sidebar.warning(
        "📊 LIVE TRADING — real SELL orders will be sent to AngelOne on Guardian exit!", icon="⚠️")

with st.sidebar.expander("🎯 Asset & Timeframe", expanded=True):
    @st.cache_data(ttl=3600)
    def load_symbol_list():
        syms = api_helper.get_all_symbols()
        return syms if syms else ["NIFTY 50", "BANK NIFTY", "FINNIFTY", "RELIANCE", "TCS"]

    all_symbols       = load_symbol_list()
    default_index     = all_symbols.index("NIFTY 50") if "NIFTY 50" in all_symbols else 0
    user_input        = st.selectbox("Underlying:", all_symbols, index=default_index)
    selected_timeframe = st.selectbox("Timeframe:", VALID_TIMEFRAMES, index=1)
    st.session_state["_selected_asset"] = user_input
    st.session_state["_selected_timeframe"] = selected_timeframe

    if st.button("🟢 Load Live Prices", width='stretch'):
        with st.spinner("Fetching live prices..."):
            fetch_and_update_tickers()
        st.toast("✅ Live prices updated", icon="🟢")
        _safe_rerun()

    if st.button("🔄 Sync Feed", width='stretch'):
        with st.spinner("Downloading market data..."):
            ok, msg = _run_sync_feed_action(user_input, selected_timeframe, source="desktop")
            if not ok:
                st.warning(f"Sync warning: {msg}")
        st.toast((f"✅ Synced {user_input}!" if ok else f"⚠️ Sync issue for {user_input}: {msg}"), icon="🔄")
        time.sleep(0.3)
        _safe_rerun()

    st.metric("LTP", st.session_state.live_price_val)

# ── Service Health Dashboard (always visible in sidebar) ─────────────────────
# ── Ghost alert cleanup ──────────────────────────────────────────────────────
# ── Strategy Engine Heartbeat ─────────────────────────────────────────────────
with st.sidebar.expander("💓 Strategy Engine Heartbeat", expanded=True):
    import time as _hb_disp
    _rc   = st.session_state.get("_render_count", 0)
    _lrt  = st.session_state.get("_last_render_ts", 0)
    _age  = round(_hb_disp.time() - _lrt, 1) if _lrt else 0
    _frag_rc = int(st.session_state.get("_atm_fragment_render_count", 0) or 0)
    _frag_lrt = float(st.session_state.get("_last_atm_fragment_ts", 0.0) or 0.0)
    _frag_age = round(_hb_disp.time() - _frag_lrt, 1) if _frag_lrt else 0
    _ap   = bool(st.session_state.get("auto_pilot_active", False))

    _hb_secs_ui = int(st.slider(
        "Engine Heartbeat (sec)",
        min_value=3,
        max_value=5,
        value=int(st.session_state.get("_engine_hb_secs", 4)),
        step=1,
        help="Deterministic strategy scan cadence during market hours. "
             "Lower = faster alerts, higher = fewer full reruns.",
        key="_engine_hb_secs_slider",
    ))
    st.session_state["_engine_hb_secs"] = _hb_secs_ui

    _hb_c1, _hb_c2 = st.columns(2)
    _hb_c1.metric("Main Rerenders", _rc,
                   help="Increments only on full-page engine cycles, not fragment-only refreshes.")
    _hb_c2.metric("ATM Fragment", _frag_rc,
                   help="Counts the fast fragment refreshes that keep the live options radar updating.")
    st.caption(f"Engine last run: {_age}s ago | ATM fragment last refresh: {_frag_age}s ago")

    _hb_frag_ts = st.session_state.get("_engine_hb_frag_ts", 0.0)
    _hb_fire_ts = st.session_state.get("_last_engine_hb_fire_ts", 0.0)
    _hb_frag_age = round(_hb_disp.time() - _hb_frag_ts, 1) if _hb_frag_ts else None
    _hb_fire_age = round(_hb_disp.time() - _hb_fire_ts, 1) if _hb_fire_ts else None
    _hb_note = (
        f"HB requested: {_hb_frag_age}s ago | "
        f"HB consumed: {_hb_fire_age}s ago"
        if (_hb_frag_age is not None or _hb_fire_age is not None)
        else "HB requested: — | HB consumed: —"
    )
    st.caption(_hb_note)

    _rr_req_ts = st.session_state.get("_last_safe_rerun_request_ts", 0.0)
    _rr_fire_ts = st.session_state.get("_last_safe_rerun_fire_ts", 0.0)
    _rr_skip_ts = st.session_state.get("_last_safe_rerun_skip_ts", 0.0)
    _rr_min_gap = float(st.session_state.get("_last_safe_rerun_min_gap", 0.0) or 0.0)
    _rr_skip_reason = str(st.session_state.get("_last_safe_rerun_skip_reason", "") or "")
    _rr_req_age = round(_hb_disp.time() - _rr_req_ts, 1) if _rr_req_ts else None
    _rr_fire_age = round(_hb_disp.time() - _rr_fire_ts, 1) if _rr_fire_ts else None
    _rr_skip_age = round(_hb_disp.time() - _rr_skip_ts, 1) if _rr_skip_ts else None
    st.caption(
        "Rerun req: "
        + (f"{_rr_req_age}s ago" if _rr_req_age is not None else "—")
        + " | fire: "
        + (f"{_rr_fire_age}s ago" if _rr_fire_age is not None else "—")
        + " | skip: "
        + (f"{_rr_skip_age}s ago" if _rr_skip_age is not None else "—")
        + (f" | gap={_rr_min_gap:.1f}s" if _rr_min_gap > 0 else "")
    )
    if _rr_skip_reason:
        st.caption(f"Rerun skip reason: {_rr_skip_reason}")

    # Live source mix diagnostics: quick visibility of active data path.
    _src_spot = str((_MC.get("spot_source", "—") if _MC else "—"))
    _src_ce   = str((_MC.get("ce_src", "—") if _MC else "—"))
    _src_pe   = str((_MC.get("pe_src", "—") if _MC else "—"))
    st.caption(f"Sources: Spot={_src_spot} | CE={_src_ce} | PE={_src_pe}")

    if _ap and api_helper.is_market_hours():
        st.success("🟢 Engine active — event-driven reruns (trade events + heartbeat)")
        st.caption(
            f"Deterministic scan cadence: every {_hb_secs_ui}s. "
            "Live prices keep updating in fragments every 2s."
        )
    elif _ap:
        st.info("⏸️ Auto-Pilot ON — low-frequency keepalive outside market hours")
    else:
        st.warning("🔴 Auto-Pilot OFF — engine stopped. Enable above to start scanning.")

with st.sidebar.expander("🚫 Alert Rejection Monitor", expanded=True):
    st.caption("Tracks blocked alerts and safety auto-fixes for this session. Resets on restart.")
    try:
        _rs = api_helper._alert_rejection_stats
        _blocked_keys = (
            "spot_stale", "signal_ttl", "cooldown", "portfolio", "global_gate",
            "too_early", "market_hours", "dedup", "acc_filter",
            "candle_stale", "low_confidence",
        )
        _adjustment_keys = ("sl_sanity", "neg_target")
        _total_blocked = sum(_rs.get(_k, 0) for _k in _blocked_keys)
        _total_adjusted = sum(_rs.get(_k, 0) for _k in _adjustment_keys)
        if _total_blocked == 0 and _total_adjusted == 0:
            st.success("✅ No blocked alerts or auto-fixes yet today")
        else:
            _rcols = st.columns(2)
            _labels = {
                "spot_stale":   "🛑 Spot STALE",
                "signal_ttl":   "⏱️ Signal TTL",
                "cooldown":     "❄️ Cooldown",
                "sl_sanity":    "🔧 SL Auto-Fixed",
                "neg_target":   "🎯 Target Auto-Fixed",
                "portfolio":    "🛡️ Portfolio",
                "global_gate":  "🚧 Global Gate",
                "too_early":    "⏰ Too Early",
                "market_hours": "🕐 After Hours",
                "dedup":        "♻️ Duplicate",
                "acc_filter":   "📊 Dry Volume",
                "candle_stale": "🕯️ Stale Candle",
                "low_confidence": "🎯 Low Confidence",
            }
            for _i, (_k, _label) in enumerate(_labels.items()):
                _v = _rs.get(_k, 0)
                if _v > 0:
                    _rcols[_i % 2].metric(_label, _v)
            st.caption(f"Blocked alerts today: **{_total_blocked}**")
            if _total_adjusted > 0:
                st.caption(f"Safety auto-fixes today: **{_total_adjusted}**")

            # v95: Detail table — show last N rejections with reason/contract/time
            _rej_log = list(reversed(getattr(api_helper, "_alert_rejection_log", [])))
            if _rej_log:
                with st.expander(f"📋 View Rejection Detail ({len(_rej_log)} entries)", expanded=False):
                    # Normalise keys — candle-stale entries have different keys than signal rejections
                    _rows = []
                    for _r in _rej_log[:100]:   # cap display at 100 rows
                        _rows.append({
                            "Time":       _r.get("time", "—"),
                            "Contract":   _r.get("contract", "—"),
                            "Reason":     _r.get("reason", "—"),
                            "Detail":     _r.get("detail", _r.get("signal", "—")),
                            "Confidence": str(_r.get("confidence", "—")),
                            "BullScore":  str(_r.get("bull_score", "—")),
                        })
                    import pandas as _rdf
                    _df_rej = _rdf.DataFrame(_rows)
                    st.dataframe(
                        _df_rej,
                        width='stretch',
                        height=min(35 * len(_rows) + 38, 400),
                        hide_index=True,
                    )
                    if st.button("🗑️ Clear Detail Log", key="_clear_rej_log"):
                        try:
                            api_helper._alert_rejection_log.clear()
                        except Exception:
                            pass
                        _safe_rerun()

            _rc1, _rc2 = st.columns(2)
            with _rc1:
                if st.button("🔄 Reset Counters", key="_reset_rej_stats"):
                    for _k in api_helper._alert_rejection_stats:
                        api_helper._alert_rejection_stats[_k] = 0
                    _safe_rerun()
            with _rc2:
                if st.button("🗑️ Clear All", key="_reset_rej_all"):
                    for _k in api_helper._alert_rejection_stats:
                        api_helper._alert_rejection_stats[_k] = 0
                    try:
                        api_helper._alert_rejection_log.clear()
                    except Exception:
                        pass
                    _safe_rerun()
    except Exception as _rs_err:
        st.caption(f"Monitor error: {_rs_err}")

    st.divider()
    st.markdown("**❄️ Re-entry Cooldown**")
    _reentry_mins = st.slider(
        "Minutes before same contract can re-enter",
        min_value=2, max_value=10, step=1,
        value=_configured_reentry_cooldown_mins(),
        key="_reentry_cooldown_mins",
        help="After an SL or exit, this many minutes must pass before the same contract can alert again."
    )

with st.sidebar.expander("🛠️ Maintenance", expanded=False):
    st.caption("Use if you see Watchdog restarting alerts that aren't visible in the UI")
    if st.button("🗑️ Clear Ghost Alerts from DB", key="clear_ghost_alerts"):
        try:
            from datetime import date as _d
            import sqlite3 as _sql
            _db = api_helper.DB_FILE
            _today_iso = _d.today().strftime("%Y-%m-%d")
            _today_dmy = _d.today().strftime("%d-%b")
            _conn = _sql.connect(_db, timeout=3)
            # Delete only rows that are clearly not from today. Keep both the
            # new ISO format and legacy "%d-%b %H:%M" rows during migration.
            _rows = _conn.execute(
                "SELECT contract, arrival_time, last_update FROM open_live_alerts"
            ).fetchall()
            _to_delete = []
            for _contract, _arrival_time, _last_update in _rows:
                _at = str(_arrival_time or "")
                _lu = str(_last_update or "")
                _is_today = (
                    _at.startswith(_today_iso) or
                    _at.startswith(_today_dmy) or
                    _lu.startswith(_today_iso) or
                    _lu.startswith(_today_dmy) or
                    (len(_lu) <= 8 and ":" in _lu)
                )
                if not _is_today:
                    _to_delete.append((_contract,))
            _deleted = 0
            if _to_delete:
                _deleted = _conn.executemany(
                    "DELETE FROM open_live_alerts WHERE contract = ?",
                    _to_delete
                ).rowcount
            _conn.commit()
            _conn.close()
            st.success(f"✅ Cleared {_deleted} ghost alert(s) from DB")
            _safe_rerun()
        except Exception as _ge:
            st.error(f"Error: {_ge}")

    st.caption("Downloads current DB for backup")
    if st.button("💾 Export DB Backup", key="export_db_backup"):
        try:
            import shutil, os
            _src = api_helper.DB_FILE
            _dst = os.path.join(os.path.dirname(_src),
                                f"trading_data_backup_{datetime.now().strftime('%Y%m%d_%H%M')}.db")
            shutil.copy2(_src, _dst)
            st.success(f"✅ Backup saved: {os.path.basename(_dst)}")
        except Exception as _be:
            st.error(f"Backup failed: {_be}")


with st.sidebar.expander("🩺 System Health", expanded=True):
    # Market Cache
    _hc_mc     = _MC and _MC.is_running
    _hc_mc_age = ((datetime.now() - _MC.get("last_update")).total_seconds()
                   if _MC and _MC.get("last_update") else 999)
    _hc_mc_ref = _MC.get("refresh_count", 0) if _MC else 0
    _hc_mc_err = _MC.get("last_error") if _MC else None
    # Show spot age from cache for data freshness visibility
    try:
        _spot_age_secs = _MC.get("spot_age_secs", 999) if _MC else 999
        _spot_age_str  = (f"Spot {_spot_age_secs:.0f}s old" if _MC else "—")
    except Exception:
        _spot_age_str = "—"
    # Market cache interval depends on market hours
    _mc_interval = "2s" if _hc_mc else "—"
    try:
        import api_helper as _ah_hc
        if not _ah_hc.is_market_hours():
            _mc_interval = "120s (market closed)"
        else:
            _mc_interval = "2s (market open)"
    except Exception:
        pass
    _mc_icon   = "🟢" if (_hc_mc and _hc_mc_age < 10 and _spot_age_secs < 10) else ("🟡" if _hc_mc else "🔴")
    _mc_status = "LIVE" if _hc_mc_age < 5 else f"{_hc_mc_age:.0f}s ago ⚠" if _hc_mc_age > 30 else f"{_hc_mc_age:.0f}s ago"
    st.markdown(
        f"{_mc_icon} **Market Cache** "
        f"<span style='color:#6e7681;font-size:0.72rem'>"
        f"{_mc_status} | {_hc_mc_ref} refreshes | Interval: {_mc_interval} | {_spot_age_str}</span>",
        unsafe_allow_html=True
    )

    # Guardian Manager + Watchdog
    _hg_mgr   = st.session_state.get("guardian_manager") or (get_or_create_manager() if GUARDIAN_AVAILABLE else None)
    _hg_count = len(_hg_mgr._guardians) if _hg_mgr and hasattr(_hg_mgr, "_guardians") else 0
    _hg_wd    = getattr(_hg_mgr, "watchdog_running", False) if _hg_mgr else False
    _hg_rst   = getattr(_hg_mgr, "watchdog_restarts", 0) if _hg_mgr else 0
    _gm_icon  = "🟢" if (_hg_mgr and _hg_wd) else ("🟡" if _hg_mgr else "🔴")
    st.markdown(
        f"{_gm_icon} **Guardian Manager** "
        f"<span style='color:#6e7681;font-size:0.72rem'>"
        f"{_hg_count} active | "
        f"Watchdog {'🟢' if _hg_wd else '🔴'} | "
        f"{_hg_rst} auto-restarts</span>",
        unsafe_allow_html=True
    )
    # Show recent watchdog restarts if any
    if _hg_mgr and _hg_rst > 0:
        _wd_rec = getattr(getattr(_hg_mgr, "_watchdog", None), "recent_restarts", [])
        for _wr in _wd_rec[-3:]:
            st.caption(f"  ♻ {_wr['contract'][-10:]} @ {_wr['ts']} (₹{_wr['entry']:.0f})")

    # Broker API
    _hb_cs    = api_helper.get_connection_health_snapshot() if hasattr(api_helper, "get_connection_health_snapshot") else api_helper.get_connection_status()
    _hb_state = "connected" if bool(_hb_cs.get("session_valid")) else _hb_cs.get("state", "unknown")
    # Derive circuit breaker status from actual attributes (no _state field)
    try:
        _cb = api_helper._CIRCUIT
        import time as _t
        if getattr(_cb, "_offline", False):
            _hb_cb = "OFFLINE"
        elif getattr(_cb, "_open_until", 0) > _t.time():
            _hb_cb = "OPEN"
        else:
            _hb_cb = "CLOSED"
    except Exception:
        _hb_cb = "?"
    _hb_icon  = "🟢" if _hb_state == "connected" else "🔴"
    st.markdown(
        f"{_hb_icon} **Broker API** "
        f"<span style='color:#6e7681;font-size:0.72rem'>"
        f"{_hb_state} | REST: {_hb_cs.get('rest_state', 'IDLE')} | CB: {_hb_cb}</span>",
        unsafe_allow_html=True
    )
    try:
        _authority_snapshot = st.session_state.get("_latest_authority_snapshot") or {}
        if not _authority_snapshot and _hg_mgr and hasattr(_hg_mgr, "get_authority_snapshot"):
            _authority_snapshot = _hg_mgr.get_authority_snapshot()
        _auth_mode = str(_authority_snapshot.get("mode") or _authority_snapshot.get("global_mode") or st.session_state.get("_global_authority_mode", GlobalAuthorityMode.SELECTIVE.value))
        _auth_state = str(_authority_snapshot.get("state") or _authority_snapshot.get("global_state") or st.session_state.get("_global_authority_state", GlobalAuthorityState.NORMAL.value))
        _auth_shadow = bool(_authority_snapshot.get("shadow_mode", st.session_state.get("_global_authority_shadow_mode", False)))
        _auth_decision = _authority_snapshot.get("decision") or _authority_snapshot.get("last_global_decision") or {}
        _auth_portfolio = _authority_snapshot.get("portfolio") or {}
        _auth_icon = "ðŸŸ¢" if _auth_state in {GlobalAuthorityState.NORMAL.value, "NORMAL"} else ("ðŸŸ¡" if _auth_state in {GlobalAuthorityState.CAUTIOUS.value, "CAUTIOUS"} else "ðŸ”´")
        st.markdown(
            f"{_auth_icon} **Authority** "
            f"<span style='color:#6e7681;font-size:0.72rem'>"
            f"{_auth_mode} | {_auth_state} | Shadow {'ON' if _auth_shadow else 'OFF'} | "
            f"Portfolio {_auth_decision.get('portfolio_risk_score', 'N/A')} | "
            f"System {_auth_decision.get('system_risk_score', 'N/A')} | "
            f"Gate {_auth_decision.get('entry_gate', 'N/A')}</span>",
            unsafe_allow_html=True
        )
        st.caption(
            f"Daily P&L {_auth_portfolio.get('daily_pnl', 'N/A')} | "
            f"Drawdown {_auth_portfolio.get('daily_drawdown', 'N/A')} ({_auth_portfolio.get('daily_drawdown_pct', 'N/A')}%) | "
            f"Exposure {_auth_portfolio.get('gross_exposure', 'N/A')} | "
            f"RiskCap {_auth_portfolio.get('capital_at_risk', 'N/A')} | "
            f"CE/PE {_auth_portfolio.get('ce_exposure', 0)}/{_auth_portfolio.get('pe_exposure', 0)} | "
            f"DirConc {_auth_portfolio.get('directional_concentration_score', 'N/A')} | "
            f"StratConc {_auth_portfolio.get('strategy_concentration_score', 'N/A')} | "
            f"Weak/Strong {_auth_portfolio.get('weak_guardian_count', 0)}/{_auth_portfolio.get('strong_guardian_count', 0)} | "
            f"Weakest {_auth_decision.get('weakest_trade_id', '-') or '-'} | "
            f"Strongest {_auth_decision.get('strongest_trade_id', '-') or '-'}"
        )
    except Exception as _auth_hc_exc:
        _log(f"[SystemHealth] authority summary failed: {_auth_hc_exc}")

    # Telegram
    try:
        _ht_nm  = st.session_state.get("_notif_manager")
        _ht_ok  = bool(_ht_nm and getattr(_ht_nm, "_tg_token", ""))
        _ht_icon = "🟢" if _ht_ok else "🟡"
    except Exception:
        _ht_icon, _ht_ok = "⚫", False
    st.markdown(
        f"{_ht_icon} **Telegram** "
        f"<span style='color:#6e7681;font-size:0.72rem'>"
        f"{'configured' if _ht_ok else 'not configured'}</span>",
        unsafe_allow_html=True
    )

    # DB Writer
    try:
        import os as _os
        _hd_db = getattr(api_helper, "DB_FILE", "")
        _hd_age = (datetime.now().timestamp() - _os.path.getmtime(_hd_db))
        _hd_icon = "🟢" if _hd_age < 30 else "🟡"
        st.markdown(
            f"{_hd_icon} **DB Writer** "
            f"<span style='color:#6e7681;font-size:0.72rem'>"
            f"last write {_hd_age:.0f}s ago</span>",
            unsafe_allow_html=True
        )
    except Exception:
        st.markdown("⚫ **DB Writer** <span style='color:#6e7681;font-size:0.72rem'>unknown</span>",
                    unsafe_allow_html=True)

    # Exception counter
    _err_count = len(_ERR_RING)
    _err_icon  = "🟢" if _err_count == 0 else ("🟡" if _err_count < 5 else "🔴")
    st.markdown(
        f"{_err_icon} **Error Log** "
        f"<span style='color:#6e7681;font-size:0.72rem'>"
        f"{_err_count} recent error{'s' if _err_count != 1 else ''}</span>",
        unsafe_allow_html=True
    )

with st.sidebar.expander("Signal Handoff Debug", expanded=False):
    _fad = _FRAGMENT_AUDIT_STATE
    _status = str(_fad.get("last_status", "idle") or "idle")
    _status_col = (
        "#34d399" if _status in ("registered", "promoted", "queued") else
        "#f59e0b" if _status in ("blocked", "consuming", "skipped_open", "consume_skipped_open", "dropped") else
        "#6e7681"
    )
    st.markdown(
        f"<div style='font-size:0.72rem;color:#8b949e'>"
        f"<b style='color:{_status_col}'>Status:</b> {_status}<br>"
        f"<b>Contract:</b> {(_fad.get('last_contract', '-') or '-')}<br>"
        f"<b>Strategy:</b> {(_fad.get('last_strategy', '-') or '-')}<br>"
        f"<b>Action:</b> {(_fad.get('last_action', '-') or '-')}<br>"
        f"<b>Queued:</b> {(_fad.get('last_queue_ts', '-') or '-')} | "
        f"<b>Promoted:</b> {(_fad.get('last_promote_ts', '-') or '-')}<br>"
        f"<b>Consumed:</b> {(_fad.get('last_consume_ts', '-') or '-')} | "
        f"<b>Result:</b> {(_fad.get('last_result_ts', '-') or '-')}"
        f"</div>",
        unsafe_allow_html=True
    )
    if _fad.get("last_reason"):
        st.caption(f"Reason: {_fad.get('last_reason')}")
    if _fad.get("last_detail"):
        st.caption(f"Detail: {_fad.get('last_detail')}")

with st.sidebar.expander("Predictive Admission V2", expanded=False):
    _pad = dict(st.session_state.get("_last_predictive_admission_result") or {})
    _pipe = dict(_pad.get("pipeline") or {})
    _curr = dict(_pad.get("current_decision") or {})
    _pred = dict(_pad.get("predictive_decision") or {})
    _sig = dict(_pad.get("live_signal") or {})
    if _pad:
        st.caption(
            f"Updated {_pad.get('updated_at', '-')} | "
            f"{_pad.get('contract', '-') or '-'} | "
            f"{_pad.get('strategy', '-') or '-'}"
        )
        _rows = [
            ("Mode", _pipe.get("mode", "-")),
            ("Profile", _pipe.get("profile", "-")),
            ("Current Decision", "ALLOW" if _pipe.get("current_allowed") else "BLOCK"),
            ("V2 Decision", _pred.get("decision", "-")),
            ("Comparison", _pipe.get("comparison", "-")),
            ("BUY Votes", _pred.get("buy_vote_count", _sig.get("buy_count", 0))),
            ("SELL Votes", _pred.get("sell_vote_count", _sig.get("sell_count", 0))),
            ("Alert Threshold", _pred.get("threshold", _sig.get("alert_threshold", 0))),
            ("Stage 1", "PASS" if _pred.get("stage1_pass") else "BLOCK"),
            ("Agreeing Strategies", ", ".join(_pred.get("agreeing_strategies", []) or _sig.get("agreeing_strategies", []) or []) or "-"),
            ("Agreeing Families", ", ".join(_pred.get("agreeing_families", []) or _sig.get("agreeing_families", []) or []) or "-"),
            ("Opposing Strategies", ", ".join(_pred.get("opposing_strategies", []) or _sig.get("opposing_strategies", []) or []) or "-"),
            ("Strategy Consensus", _pred.get("strategy_consensus_score", "-")),
            ("Underlying Direction", _pred.get("underlying_direction_score", "-")),
            ("Option Premium", _pred.get("option_premium_strength_score", "-")),
            ("Confidence", _pred.get("confidence_score", "-")),
            ("Entry Health", _pred.get("entry_health_score", "-")),
            ("Data Quality", _pred.get("data_quality_score", "-")),
            ("Option Suitability", _pred.get("option_suitability_score", "-")),
            ("Base Score", _pred.get("base_predictive_score", "-")),
            ("Bonuses", ", ".join(f"{k}:{v}" for k, v in ((_pred.get("bonuses") or {}).items())) or "-"),
            ("Penalties", ", ".join(f"{k}:{v}" for k, v in ((_pred.get("penalties") or {}).items())) or "-"),
            ("Final Score", _pred.get("final_predictive_score", "-")),
            ("Required Score", _pred.get("required_predictive_score", "-")),
            ("Weakest", _pred.get("weakest_component", "-")),
            ("Missing Data", ", ".join(_pred.get("missing_inputs", []) or []) or "-"),
            ("Hard Floor Failures", ", ".join(_pred.get("hard_floor_failures", []) or []) or "-"),
            ("Current Reason", _curr.get("reason", "-")),
            ("V2 Reason", _pred.get("reason", "-")),
        ]
        st.dataframe(pd.DataFrame(_rows, columns=["Field", "Value"]), width='stretch', hide_index=True)
    else:
        st.caption("No predictive admission decision captured yet.")

with st.sidebar.expander("Feature Audit", expanded=False):
    _fa_rows = list(_FEATURE_AUDIT)[-25:]
    if _fa_rows:
        for _evt in reversed(_fa_rows):
            _evt_status = str(_evt.get("status", "") or "")
            _evt_col = (
                "#34d399" if _evt_status in ("registered", "queued", "promoted", "heartbeat", "telegram_sent", "guardian_started", "saved", "updated") else
                "#f59e0b" if _evt_status in ("blocked", "consuming", "skipped_open", "dropped", "telegram_failed", "guardian_failed", "save_failed") else
                "#6e7681"
            )
            st.markdown(
                f"<div style='font-size:0.66rem;color:#8b949e;padding:2px 0'>"
                f"<span style='color:#6e7681'>{_evt.get('ts', '')}</span> "
                f"<b style='color:{_evt_col}'>{_evt.get('feature', '')}</b> "
                f"{_evt_status}"
                + (f" | {_evt.get('contract', '')}" if _evt.get("contract") else "")
                + (f" | {_evt.get('strategy', '')}" if _evt.get("strategy") else "")
                + f"<br><span style='color:#8b949e'>{_evt.get('detail', '')}</span>"
                f"</div>",
                unsafe_allow_html=True
            )
    else:
        st.caption("No feature events yet.")

with st.sidebar.expander("🤖 Auto-Pilot", expanded=True):
    auto_scan = st.toggle("📡 AUTO-PILOT", value=st.session_state.auto_pilot_active, key="radar_toggle")
    st.session_state.auto_pilot_active = auto_scan
    if not auto_scan:
        st.session_state.auto_pilot_started = False

    # ── Pause Refresh — user can interact with Guardian panel without freeze ──
    if auto_scan:
        if "_auto_refresh_paused" not in st.session_state:
            st.session_state._auto_refresh_paused = False
        _prev_pause = st.session_state._auto_refresh_paused
        st.session_state._auto_refresh_paused = st.toggle(
            "⏸ Pause Auto-Refresh",
            value=_prev_pause,
            key="_pause_refresh_toggle",
            help=(
                "Pause page reload to interact with Guardian panel or tables. "
                "Guardian bot continues monitoring in background. "
                "Resume to get live price updates."
            ),
        )
        if st.session_state._auto_refresh_paused:
            st.info("⏸ Paused — Guardian active in background")

    # ── Active cooldowns ──────────────────────────────────────────────────────
    _now_cd = datetime.now()
    _active_cd = {k: v for k, v in _TRADE_COOLDOWN.items() if _now_cd < v}
    if _active_cd:
        st.markdown("**⏱ Re-entry blocked (cooldown):**")
        for _c, _exp in sorted(_active_cd.items()):
            _cd_status = _cooldown_status(_c)
            _rem = float(_cd_status.get("remaining_seconds", 0.0)) / 60.0
            if _cd_status.get("blocked"):
                st.caption(f"  `{_c[-12:]}` — {_rem:.0f}m remaining")

    min_accuracy_filter = st.slider("🎯 Min Accuracy Filter (%)", 0, 100, 70, 5)
    st.session_state["_min_accuracy_filter"] = min_accuracy_filter
    alert_threshold = st.slider(
        "🚨 Alert Threshold (strategies)", 1, 5, 3,
        help="1 = WATCH alert on any signal | 3 = full alert on consensus | 5 = very strict"
    )
    from market_intelligence import (
        ALERT_ADMISSION_MODE_CURRENT_STRICT,
        ALERT_ADMISSION_MODE_LEGACY,
        ALERT_ADMISSION_MODE_PREDICTIVE_V2_ACTIVE,
        ALERT_ADMISSION_MODE_PREDICTIVE_V2_SHADOW,
        PREDICTIVE_PROFILE_BALANCED,
        PREDICTIVE_PROFILE_CONFIRMATION,
        PREDICTIVE_PROFILE_MOMENTUM,
    )
    admission_mode = st.selectbox(
        "Admission Mode",
        [
            ALERT_ADMISSION_MODE_LEGACY,
            ALERT_ADMISSION_MODE_CURRENT_STRICT,
            ALERT_ADMISSION_MODE_PREDICTIVE_V2_SHADOW,
            ALERT_ADMISSION_MODE_PREDICTIVE_V2_ACTIVE,
        ],
        index=2,
        help="Predictive V2 runs in shadow by default. Shadow logs V2 decisions without changing live registration.",
    )
    predictive_profile = st.selectbox(
        "Predictive Profile",
        [PREDICTIVE_PROFILE_BALANCED, PREDICTIVE_PROFILE_MOMENTUM, PREDICTIVE_PROFILE_CONFIRMATION],
        index=0,
        help="Balanced is the default predictive profile. Momentum and Confirmation use stricter internal rules.",
    )
    st.session_state["_alert_admission_mode"] = admission_mode
    st.session_state["_predictive_profile"] = predictive_profile
    watch_threshold = max(1, alert_threshold - 2)   # WATCH fires 2 lower than full alert
    strategy_mode = st.radio(
        "Brain Mode:", ["V1 (4 strategies)", "V2 (11 strategies)"],
        index=1, help="V2 uses 11 strategies including Market Structure Engine",
    )

    # WebSocket toggle — auto-starts on market open for tick-by-tick prices
    _ws_auto_start = (not api_helper.LIVE_FEED.is_running() and
                      st.session_state.get("auto_pilot_active", False))
    ws_toggle = st.toggle("⚡ WebSocket Feed (sub-second)", value=api_helper.LIVE_FEED.is_running(),
                          key="ws_toggle",
                          help="Enables Angel One WebSocket for tick-by-tick prices. "
                               "Auto-starts when Auto-Pilot is ON.")
    if (ws_toggle or _ws_auto_start) and not api_helper.LIVE_FEED.is_running():
        # v79 FIX: subscribed BANK NIFTY / FINNIFTY / SENSEX over WebSocket on
        # every startup even though this tool only ever trades NIFTY. Trimmed
        # to NIFTY-only (plus whatever option contracts get added dynamically
        # via market_cache) to cut unnecessary subscription/quote load.
        _ws_syms = ["NIFTY 50", user_input, "NIFTY"]
        ok = api_helper.start_websocket_for_symbols(_ws_syms)
        if ok:
            _log("[Dashboard] WebSocket auto-started with index + CE/PE tokens")
        st.toast("⚡ WebSocket live" if ok else "⚠ WebSocket unavailable — using REST", icon="⚡")

    # AI Trade Analyst API key (for alert card commentary)
    with st.expander("🤖 AI Analyst Config", expanded=False):
        _ai_key = st.text_input("Anthropic API Key (for AI commentary)",
                                 value=st.session_state.get("_ai_api_key",""),
                                 type="password", key="ai_key_input",
                                 help="Get from console.anthropic.com — enables 🤖 AI Analysis button in alert cards")
        if _ai_key:
            st.session_state["_ai_api_key"] = _ai_key
            st.caption("✅ AI key set — click 🤖 AI Analysis in any alert card")
        else:
            st.caption("Without an API key, rule-based commentary is used instead")

    # ── Telegram + Voice Notification Config ──────────────────────────────
    with st.expander("📱 Notifications (Telegram + Voice)", expanded=False):
        st.caption("Get alerted on mobile even when away from screen.")

        # key="_tg_token" means Streamlit stores the widget value DIRECTLY into
        # st.session_state["_tg_token"] — same key the auto-loader and notification
        # manager read. Previously key="tg_token_input" was a different key,
        # causing auto-loaded values to never appear in the displayed fields.
        _tg_token = st.text_input(
            "Telegram Bot Token",
            type="password", key="_tg_token",
            help="From @BotFather → /newbot → copy the token"
        )
        _tg_chat = st.text_input(
            "Telegram Chat ID",
            key="_tg_chat_id",
            help="Get via api.telegram.org/bot<TOKEN>/getUpdates → chat.id"
        )
        _tts_on = st.toggle("🔊 Voice alerts (Windows TTS)", key="tts_toggle",
                             help="Speaks alert text aloud via Windows text-to-speech (pyttsx3)")

        # No explicit sync needed — key="_tg_token" / key="_tg_chat_id"
        # make Streamlit manage session state directly via the widget.

        # Initialize / update notification manager
        # Only pass credentials if the user has actually entered them (or they
        # were auto-loaded from telegram_config.env). Passing empty strings
        # would overwrite auto-loaded credentials on every render.
        try:
            from notifications import get_notification_manager
            _cur_token = st.session_state.get("_tg_token", "")
            _cur_chat  = st.session_state.get("_tg_chat_id", "")
            _nm = get_notification_manager(
                **({} if not (_cur_token or _cur_chat) else {
                    "tg_token":   _cur_token,
                    "tg_chat_id": _cur_chat,
                }),
                tts_enabled=_tts_on,
            )
            st.session_state["_notif_manager"] = _nm
            # Show loaded-from-file indicator
            if _cur_token and not _tg_token:
                st.caption(f"✅ Loaded from telegram_config.env "
                           f"(token: ...{_cur_token[-6:]})")
        except Exception:
            pass

        nt1, nt2 = st.columns(2)
        if nt1.button("📤 Test Telegram", key="test_tg"):
            try:
                nm_t = st.session_state.get("_notif_manager")
                if nm_t and nm_t.test_telegram():
                    st.success("✅ Telegram connected!")
                else:
                    st.error("❌ Check token + chat ID")
            except Exception as e:
                st.error(f"Error: {e}")
        if nt2.button("🔊 Test Voice", key="test_tts"):
            try:
                from notifications import _speak
                _speak("Test. H F T Pro Terminal Guardian Bot is active.")
                st.success("✅ Voice test sent")
            except Exception:
                st.warning("pyttsx3 not installed — run: pip install pyttsx3")

        st.markdown(
            '<div style="background:#0d1117;border:1px solid #21262d;border-radius:4px;'
            'padding:6px 8px;font-size:0.67rem;color:#6e7681">'
            '<b style="color:#8b949e">Setup steps:</b><br>'
            '1. Message <b>@BotFather</b> on Telegram → /newbot<br>'
            '2. Copy the token above<br>'
            '3. Start your bot, then visit:<br>'
            '   api.telegram.org/bot&lt;TOKEN&gt;/getUpdates<br>'
            '4. Copy <b>chat.id</b> from the result<br>'
            '5. Click Test Telegram ✅'
            '</div>',
            unsafe_allow_html=True
        )

    if st.button("🗑️ Clear Alert Log"):
        st.session_state.live_alerts = []
        _safe_rerun()
    if st.button("🗑️ Clear Today's Open Alerts"):
        api_helper.clear_stale_alerts()
        st.session_state.open_live_alerts = {}
        _safe_rerun()

with st.sidebar.expander("📐 Position Sizing & Risk", expanded=True):
    # ── Lot size (NSE revises this — keep configurable) ────────────────────
    _lot_size_ui = st.number_input(
        "NIFTY Lot Size", min_value=1, max_value=200,
        value=st.session_state.get("_lot_size", api_helper.NIFTY_LOT_SIZE),
        key="_lot_size",
        help="NSE revises NIFTY lot size periodically. Update here when NSE announces a change."
    )

    st.markdown("**Execution Mode**")
    _sizing_mode = st.radio(
        "Position sizing method",
        ["Fixed Lots", "Capital Based", "Risk Based"],
        index=["Fixed Lots","Capital Based","Risk Based"].index(
            st.session_state.get("_sizing_mode","Fixed Lots")),
        key="_sizing_mode",
        label_visibility="collapsed",
        help="Fixed: always trade N lots. Capital Based: compute lots from ₹ per trade. "
             "Risk Based: compute lots so max loss = % of account.",
    )

    if _sizing_mode == "Fixed Lots":
        _fixed_lots_ui = st.number_input(
            "Number of Lots", min_value=1, max_value=50,
            value=st.session_state.get("_fixed_lots", 10),
            key="_fixed_lots",
            help="Every alert places exactly this many lots."
        )
        _account_cap = st.number_input(
            "Account Capital (₹)", min_value=10_000, max_value=5_00_00_000,
            value=st.session_state.get("_account_capital", 5_00_000),
            step=10_000, key="_account_capital",
        )

    elif _sizing_mode == "Capital Based":
        _capital_per_trade = st.number_input(
            "Capital Per Trade (₹)", min_value=5_000, max_value=50_00_000,
            value=st.session_state.get("_capital_per_trade", 25_000),
            step=5_000, key="_capital_per_trade",
            help="Lots = Capital Per Trade ÷ (Entry × Lot Size)"
        )
        _account_cap = st.number_input(
            "Account Capital (₹)", min_value=10_000, max_value=5_00_00_000,
            value=st.session_state.get("_account_capital", 5_00_000),
            step=10_000, key="_account_capital",
        )
        # Live preview
        _prev_entry = st.session_state.get("_atm_ce_ltp", 144) or 144
        _prev_one_lot = _prev_entry * _lot_size_ui
        _prev_lots = max(1, int(_capital_per_trade / _prev_one_lot)) if _prev_one_lot else 1
        st.caption(f"📊 At current ATM ≈ ₹{_prev_entry:.0f}: "
                   f"₹{_prev_one_lot:,.0f}/lot → **{_prev_lots} lot(s)** "
                   f"≈ ₹{_prev_lots * _prev_one_lot:,.0f} deployed")

    elif _sizing_mode == "Risk Based":
        _risk_pct_ui = st.number_input(
            "Risk Per Trade (%)", min_value=0.1, max_value=5.0,
            value=st.session_state.get("_risk_pct", 1.0),
            step=0.1, format="%.1f", key="_risk_pct",
            help="Maximum loss per trade as % of account capital. "
                 "Lots = (Account × Risk%) ÷ (SL_dist × Lot_Size)"
        )
        _account_cap = st.number_input(
            "Account Capital (₹)", min_value=10_000, max_value=5_00_00_000,
            value=st.session_state.get("_account_capital", 5_00_000),
            step=10_000, key="_account_capital",
        )
        _max_risk_rs = _account_cap * _risk_pct_ui / 100
        st.caption(f"💸 Max loss per trade: **₹{_max_risk_rs:,.0f}**")

    st.divider()
    _col_mp, _col_me = st.columns(2)
    with _col_mp:
        _max_positions_ui = st.number_input(
            "Max Positions", min_value=1, max_value=50,
            value=st.session_state.get("_max_positions", 50),
            key="_max_positions",
            help="Maximum number of simultaneously open alert positions."
        )
    with _col_me:
        _max_exposure_ui = st.number_input(
            "Max Exposure %", min_value=10, max_value=100,
            value=st.session_state.get("_max_exposure_pct", 50),
            key="_max_exposure_pct",
            help="Max total capital deployed across all open positions, as % of account capital."
        )
    _max_exp_rs = st.session_state.get("_account_capital", 5_00_000) * _max_exposure_ui / 100
    _n_open_now = len(st.session_state.get("open_live_alerts", {}))
    st.caption(
        f"🛡️ Max capital deployable across all open positions: **₹{_max_exp_rs:,.0f}**  \n"
        f"*(= account ₹{st.session_state.get('_account_capital',500000):,.0f} × {_max_exposure_ui}%)*  \n"
        f"Currently open: **{_n_open_now} position(s)**"
    )

    st.divider()
    st.markdown("**🎯 Strike Selection Mode**")
    _strike_mode = st.radio(
        "Which strike to alert on",
        ["ATM Only", "ATM+1 Dynamic", "Ladder Optimized"],
        index=["ATM Only","ATM+1 Dynamic","Ladder Optimized"].index(
            st.session_state.get("_strike_mode","ATM Only")),
        key="_strike_mode",
        label_visibility="collapsed",
        help=(
            "ATM Only: always alert on the exact ATM strike (default).\n"
            "ATM+1 Dynamic: if ladder shows bullish expansion → alert on ATM+1 CE; "
            "bearish → ATM-1 PE.\n"
            "Ladder Optimized: pick the strike with the best premium ratio "
            "based on migration speed."
        )
    )
    if _strike_mode == "ATM+1 Dynamic":
        st.caption("📈 Bullish: alert ATM+1 CE | 📉 Bearish: alert ATM-1 PE")
    elif _strike_mode == "Ladder Optimized":
        st.caption("🎯 Picks strike with highest expansion vs ATM from ladder analysis")

    st.divider()
    st.markdown("**📊 Partial Profit Booking**")
    _partial_enabled_ui = st.checkbox(
        "Enable Partial Booking at Target 1",
        value=st.session_state.get("_partial_booking_enabled", True),
        key="_partial_booking_enabled",
        help="When enabled: sell partial% at Target 1, lock SL to entry, "
             "Guardian continues monitoring the remainder.",
    )
    if _partial_enabled_ui:
        _partial_pct_ui = st.select_slider(
            "Exit % at Target 1",
            options=[25, 33, 50, 67, 75],
            value=st.session_state.get("_partial_booking_pct", 50),
            key="_partial_booking_pct",
            format_func=lambda x: f"{x}%",
            help="% of position to exit when Target 1 price is reached.",
        )
        _remain_pct = 100 - _partial_pct_ui
        st.caption(
            f"At Target 1: sell **{_partial_pct_ui}%** → lock SL at entry → "
            f"Guardian trails remaining **{_remain_pct}%**"
        )
        _example_lots = int(st.session_state.get("_fixed_lots", 1))
        _lots_exit = max(1, round(_example_lots * _partial_pct_ui / 100))
        _lots_rem  = _example_lots - _lots_exit
        if _lots_rem >= 1:
            st.caption(f"📦 Example: {_example_lots} lots → exit {_lots_exit}, remain {_lots_rem}")
        else:
            st.caption("⚠️ Need ≥ 2 lots for partial exit. With 1 lot: full exit at target.")

    st.divider()
    st.markdown("**⚡ Guardian Authority Mode (Global)**")
    # v84: separate global on/off switch, distinct from the per-alert toggle
    # inside each TPC card. Per-alert toggles still exist for fine control on
    # an individual position; this is a single switch for two purposes:
    #   1. Sets the DEFAULT authority_mode every NEW Guardian starts with.
    #   2. Kill switch: immediately applies to every CURRENTLY RUNNING Guardian.
    #
    # v96c FIX: The old code had a critical bug — it only pushed the value to
    # running bots inside `if _auth_global_ui != _auth_global_prev:`.
    # On every Streamlit rerun BOTH values are read from session_state so they
    # are always equal; the condition is permanently False after the first
    # toggle click. Result: if a new alert was registered AFTER the toggle, or
    # if the page was refreshed (which resets bot.authority_mode to False on
    # re-spawn), none of the subsequent guardians ever got authority_mode=True.
    # This is exactly why trades kept running past Health 27/100 without auto-exit.
    #
    # Fix: ALWAYS sync the global flag to every running guardian on every rerun.
    # The sync is a single in-memory write (no API calls), costs ~microseconds,
    # and ensures the flag is NEVER stale regardless of toggle timing, page
    # refreshes, or session restores.
    _global_mode_options = [
        GlobalAuthorityMode.OFF.value,
        GlobalAuthorityMode.SELECTIVE.value,
        GlobalAuthorityMode.FULL.value,
        GlobalAuthorityMode.EMERGENCY.value,
    ]
    _current_global_mode = normalize_global_mode(
        st.session_state.get("_global_authority_mode", GlobalAuthorityMode.SELECTIVE.value)
    )
    _auth_global_mode = st.selectbox(
        "Global Authority Mode",
        options=_global_mode_options,
        index=_global_mode_options.index(_current_global_mode),
        key="_global_authority_mode_select",
        help="OFF disables the portfolio supervisor. SELECTIVE respects per-trade modes. FULL enables eligible full-lifecycle authority. EMERGENCY forces safety posture.",
    )
    st.session_state["_global_authority_mode"] = _auth_global_mode
    _auth_global_prev = st.session_state.get("_authority_mode_global", False)
    _auth_shadow_ui = st.toggle(
        "Shadow Global Authority",
        value=bool(st.session_state.get("_global_authority_shadow_mode", False)),
        key="_global_authority_shadow_mode",
        help="Publish and log authority decisions without enabling portfolio-level auto-actions.",
    )
    with st.expander("Advanced / Legacy Compatibility", expanded=False):
        st.caption("Legacy boolean auto-execute is kept only for old rows and restored sessions. Modern Global / Individual Authority modes are now the source of truth.")
        _auth_global_ui = st.toggle(
            "Legacy Auto-execute exits without confirmation",
            value=bool(st.session_state.get("_authority_mode_global", _auth_global_mode in {GlobalAuthorityMode.FULL.value, GlobalAuthorityMode.EMERGENCY.value})),
            key="_authority_mode_global",
            help=(
                "Compatibility toggle for old Guardian rows that still store authority as a boolean. "
                "New trades should use the explicit Individual Authority Mode selector."
            ),
        )
    # v96c FIX: ALWAYS sync — not just on toggle change.
    # This runs on every sidebar render (every rerun / every 3s auto-refresh),
    # so authority_mode is continuously kept in sync with the global toggle
    # even after page refresh, session restore, or new-alert registration.
    # Also writes api_helper._GLOBAL_AUTHORITY_MODE so the background watchdog
    # thread can read it without touching session_state (not thread-safe).
    _authority_runtime_ui = get_authority_runtime_state()
    _global_control_ui = dict((_authority_runtime_ui.get("mode_control", {}) or {}).get("global", {}) or {})
    _prev_global_requested_mode = str(_global_control_ui.get("requested_mode", st.session_state.get("_global_authority_mode", GlobalAuthorityMode.SELECTIVE.value)) or st.session_state.get("_global_authority_mode", GlobalAuthorityMode.SELECTIVE.value))
    _global_request = None
    if _prev_global_requested_mode != _auth_global_mode:
        _global_request = record_authority_mode_request(
            scope="GLOBAL",
            requested_mode=_auth_global_mode,
            old_mode=str(_global_control_ui.get("effective_mode", _prev_global_requested_mode) or _prev_global_requested_mode),
            ui_session_id=_ui_session_id(),
        )
        _log(
            f"[AuthorityModeRequest] request_id={_global_request['request_id']} scope=GLOBAL trade_id= "
            f"old_mode={_global_request['old_mode']} requested_mode={_auth_global_mode} "
            f"ui_session_id={_global_request['ui_session_id']} requested_at={_global_request['requested_at']}"
        )
    try:
        api_helper._GLOBAL_AUTHORITY_MODE = _auth_global_ui
        api_helper._GLOBAL_AUTHORITY_SETTINGS = {
            "mode": st.session_state.get("_global_authority_mode", GlobalAuthorityMode.SELECTIVE.value),
            "state": st.session_state.get("_global_authority_state", GlobalAuthorityState.NORMAL.value),
            "shadow_mode": bool(_auth_shadow_ui),
        }
        update_authority_runtime_state(
            global_mode=st.session_state.get("_global_authority_mode", GlobalAuthorityMode.SELECTIVE.value),
            global_state=st.session_state.get("_global_authority_state", GlobalAuthorityState.NORMAL.value),
            shadow_mode=bool(_auth_shadow_ui),
            global_state_context=st.session_state.get("_global_authority_machine_context", {}),
            legacy_guardian_auto_execute=bool(_auth_global_ui),
            individual_overrides=st.session_state.get("_authority_trade_overrides", {}),
        )
    except Exception:
        pass
    try:
        _gm_auth_apply = (st.session_state.get("guardian_manager") or
                           (get_or_create_manager() if GUARDIAN_AVAILABLE else None))
        _n_applied = 0
        if _gm_auth_apply:
            _global_apply = _gm_auth_apply.set_global_authority_mode(
                request=_global_request,
                global_mode=st.session_state.get("_global_authority_mode", GlobalAuthorityMode.SELECTIVE.value),
                global_state=st.session_state.get("_global_authority_state", GlobalAuthorityState.NORMAL.value),
                state_context=st.session_state.get("_global_authority_machine_context", {}),
                shadow_mode=bool(_auth_shadow_ui),
            )
            _n_applied = int((_global_apply or {}).get("active_guardians", getattr(_gm_auth_apply, "active_count", 0)) or 0)
        if _n_applied and (_auth_global_ui != _auth_global_prev):
            # Only toast when value actually just changed (avoid every-rerun toasts)
            st.toast(f"⚡ Authority Mode {'ON' if _auth_global_ui else 'OFF'} — "
                     f"applied to {_n_applied} active Guardian(s)", icon="⚡")
    except Exception as _gae:
        _log(f"[GlobalAuthority] Sync failed: {_gae}")
    st.caption(
        f"Global Mode: {st.session_state.get('_global_authority_mode', GlobalAuthorityMode.SELECTIVE.value)} | "
        f"Legacy Auto-Execute: {'ON' if _auth_global_ui else 'OFF'} | "
        f"Shadow: {'ON' if _auth_shadow_ui else 'OFF'}"
    )
    _global_control_view = dict((get_authority_runtime_state().get("mode_control", {}) or {}).get("global", {}) or {})
    if _global_control_view:
        st.caption(
            f"Requested: {_global_control_view.get('requested_mode', '-')} | "
            f"Applied: {_global_control_view.get('configured_mode', '-')} | "
            f"Effective: {_global_control_view.get('effective_mode', '-')} | "
            f"ACK: {_global_control_view.get('ack_status', 'UNKNOWN')} | "
            f"ACK Time: {_global_control_view.get('ack_time', '-')}"
        )
    if st.session_state.get("_global_authority_mode") == GlobalAuthorityMode.EMERGENCY.value:
        st.warning("Emergency Global Authority mode is active. New alerts should remain blocked until recovery is verified.")
    elif _auth_global_ui:
        st.warning("Legacy Guardian auto-execute compatibility is ON. New trades should be managed through explicit Individual Authority modes.")


# ─────────────────────────────────────────────────────────────────────────────
# TABS
# ─────────────────────────────────────────────────────────────────────────────
# ── Live Signal Banner Fragment ──────────────────────────────────────────────
# Shows WATCH BUY / CONSENSUS BUY / MONITORING with LIVE spot price.
# Runs every 2 seconds independently — spot never freezes at render time.
# Signal count/threshold from main flow; spot always from market_cache.
@st.fragment(run_every=2)
def _signal_banner_fragment():
    """Live strategy matrix signal banner — spot updates every 2 seconds."""
    try:
        st.session_state["_signal_banner_fragment_count"] = st.session_state.get("_signal_banner_fragment_count", 0) + 1
        st.session_state["_last_signal_banner_fragment_ts"] = time.time()
    except Exception:
        pass

    _sig = st.session_state.get("_live_strategy_signal", {})
    if not _sig:
        return

    _action      = _sig.get("action", "NONE")
    _buy_c       = _sig.get("buy_count", 0)
    _sell_c      = _sig.get("sell_count", 0)
    _alert_thr   = _sig.get("alert_threshold", 3)
    _watch_thr   = _sig.get("watch_threshold", 2)
    _sig_text    = _sig.get("signal_text", "")
    _fast_act    = _sig.get("fast_act")
    _fast_src    = _sig.get("fast_source", "")

    # Live spot — always from market_cache (updated by WS background thread)
    _live_sp  = (_MC.get("spot_price", 0) or 0) if _MC else 0
    _live_src = (_MC.get("spot_source", "WS") or "WS") if _MC else "WS"
    if _live_sp <= 0:
        _live_sp  = st.session_state.get("_atm_spot_val", 0) or 0
        _live_src = "CACHE"
    _spot_lbl = f"Spot ₹{_live_sp:,.2f} ({_live_src})" if _live_sp > 0 else ""
    _latest_outcome = st.session_state.get("_latest_signal_outcome", {}) or {}
    _outcome_age = time.time() - float(_latest_outcome.get("ts", 0) or 0)
    _same_action = str(_latest_outcome.get("action", "") or "") == _action
    _is_alert_state = _action in ("BUY", "SELL") or _buy_c >= _alert_thr or _sell_c >= _alert_thr

    if (
        _is_alert_state and
        _latest_outcome.get("status") == "blocked" and
        _same_action and
        _outcome_age <= 20
    ):
        _blocked_reason = str(_latest_outcome.get("reason", "Registration blocked") or "Registration blocked")
        if _action == "BUY":
            st.warning(f"🚫 **ALERT BUY BLOCKED** — {_blocked_reason} — {_spot_lbl}")
        elif _action == "SELL":
            st.warning(f"🚫 **ALERT SELL BLOCKED** — {_blocked_reason} — {_spot_lbl}")
        else:
            st.warning(f"🚫 **ALERT BLOCKED** — {_blocked_reason} — {_spot_lbl}")
        return

    if _action in ("BUY", "SELL") or _buy_c >= _alert_thr or _sell_c >= _alert_thr:
        # ── Alert-level signal: threshold met → registers CE/PE option trade ──
        n_strats = _sig.get("n_strats", 13)
        if (_action == "BUY") or (_buy_c >= _alert_thr and _sell_c == 0):
            st.success(f"🚀 **ALERT BUY ({_buy_c} signals, threshold={_alert_thr}):** "
                       f"{_sig_text} — {_spot_lbl}")
        elif (_action == "SELL") or (_sell_c >= _alert_thr and _buy_c == 0):
            st.error(f"🩸 **ALERT SELL ({_sell_c} signals, threshold={_alert_thr}):** "
                     f"{_sig_text} — {_spot_lbl}")
        else:
            st.warning(f"⚡ **MIXED SIGNAL** — Buy:{_buy_c} Sell:{_sell_c} — {_spot_lbl}")
    elif _fast_act == "BUY":
        st.error(f"🔥 **{_fast_src} INSTANT BUY** — {_sig_text} — {_spot_lbl}")
    elif _fast_act == "SELL":
        st.error(f"🔥 **{_fast_src} INSTANT SELL** — {_sig_text} — {_spot_lbl}")
    elif _buy_c >= _watch_thr:
        st.warning(f"👁 **WATCH BUY ({_buy_c} signals, need {_alert_thr})** — {_spot_lbl}")
    elif _sell_c >= _watch_thr:
        st.warning(f"👁 **WATCH SELL ({_sell_c} signals, need {_alert_thr})** — {_spot_lbl}")
    else:
        st.info(f"⏳ Monitoring — {_sig_text} | Buy:{_buy_c} Sell:{_sell_c} "
                f"(need {_alert_thr}) — {_spot_lbl}")


# ── Premium Box Fragment ─────────────────────────────────────────────────────
# Shows live CE/PE prices, signal status, and active trade metrics.
# Reads from session_state (populated by main ATM flow on each page render).
# Runs every 2 seconds independently — timestamp, prices, and P&L always fresh.
@st.fragment(run_every=2)
def _premium_box_fragment():
    """Live CE/PE premium box — no full-page rebuild, no stuck prices."""
    try:
        from api_helper import LIVE_FEED as _LF_pb
    except Exception:
        _LF_pb = None

    _pb_ce_contract = st.session_state.get("_live_ce_target", "") or st.session_state.get("_atm_ce_contract", "")
    _pb_pe_contract = st.session_state.get("_live_pe_target", "") or st.session_state.get("_atm_pe_contract", "")
    _pb_ce_alert    = st.session_state.get("_live_ce_alert")
    _pb_pe_alert    = st.session_state.get("_live_pe_alert")

    # ── Get freshest prices directly from WebSocket ───────────────────────
    def _pb_price(contract, fallback_key):
        if _LF_pb and contract:
            _p = _LF_pb.get_fresh_price(contract, max_age_seconds=8)
            if _p and _p > 0:
                return _p, "WS"
        _cached = (_MC.get(fallback_key, 0) or 0) if _MC else 0
        if _cached > 0:
            return _cached, _MC.get(fallback_key.replace("_ltp","_src"), "REST")
        return st.session_state.get(f"_atm_{fallback_key.replace('_ltp','')}ltp", 0), "STALE"

    _pb_ce_ltp, _pb_ce_src = _pb_price(_pb_ce_contract, "ce_ltp")
    _pb_pe_ltp, _pb_pe_src = _pb_price(_pb_pe_contract, "pe_ltp")

    # ── Get price ages for color coding ──────────────────────────────────
    def _pb_age_color(contract):
        if not _LF_pb or not contract: return "#6e7681"
        age = _LF_pb.get_price_age(contract)
        if age < 5:  return "#34d399"
        if age < 30: return "#f59e0b"
        return "#f87171"

    _pb_ts      = datetime.now().strftime("%H:%M:%S")
    _ce_col_pb  = _pb_age_color(_pb_ce_contract)
    _pe_col_pb  = _pb_age_color(_pb_pe_contract)
    ce_col, pe_col = st.columns(2)

    with ce_col:
        _ce_ltp_disp = f"₹{_pb_ce_ltp:,.2f} ({_pb_ce_src})" if _pb_ce_ltp else "—"
        st.markdown(
            f"<h4>📈 CE: <code>{_pb_ce_contract}</code> — "
            f"<span style='color:{_ce_col_pb}'>{_ce_ltp_disp}</span> "
            f"<small style='color:#484f58;font-size:0.6rem'>@{_pb_ts}</small></h4>",
            unsafe_allow_html=True)
        if _pb_ce_alert:
            st.success(f"🔥 **{_pb_ce_alert.get('Strategy','?')} TRIGGERED!**")
            m1, m2, m3, m4 = st.columns(4)
            _ltp_now = _pb_ce_ltp or _safe_float(
                str(_pb_ce_alert.get("Current Price", 0)).replace("₹","").replace(",",""))
            m1.metric("LTP",      f"₹{_ltp_now:,.2f}")
            m2.metric("🟢 Entry", str(_pb_ce_alert.get("Entry", "—")))
            m3.metric("🛑 SL",    str(_pb_ce_alert.get("Stop Loss", "—")))
            m4.metric("🎯 TGT",   str(_pb_ce_alert.get("Target", "—")))
            # Live P&L
            _ep = _safe_float(str(_pb_ce_alert.get("Entry", 0)).replace("₹","").replace(",",""))
            if _ep > 0 and _ltp_now > 0:
                _pnl_pct = (_ltp_now - _ep) / _ep * 100
                _qty_pb_ce = int(_pb_ce_alert.get("_lots", 1) or 1) * int(_pb_ce_alert.get("_lot_size", api_helper.NIFTY_LOT_SIZE) or api_helper.NIFTY_LOT_SIZE)
                _pnl_rs  = (_ltp_now - _ep) * _qty_pb_ce  # v79 FIX: was hardcoded *75 (1 lot)
                _pnl_col = "🟢" if _pnl_pct >= 0 else "🔴"
                st.caption(f"{_pnl_col} P&L: {_pnl_pct:+.2f}%  (₹{_pnl_rs:+,.0f})")
        else:
            # Check if a signal was BLOCKED (SL > Entry or other gate)
            _ce_blocked_msg = st.session_state.pop("_ce_signal_blocked", None)
            if _ce_blocked_msg:
                st.warning(_ce_blocked_msg)
            elif _pb_ce_ltp:
                st.info(f"Consolidating: ₹{_pb_ce_ltp:,.2f} ({_pb_ce_src})")
            else:
                st.info("Waiting for CE price...")

        # ── Sizing preview for CE (uses option premium, not NIFTY spot) ──────
        if _pb_ce_ltp and _pb_ce_ltp > 0:
            try:
                _sp_lotsize = int(st.session_state.get("_lot_size", api_helper.NIFTY_LOT_SIZE))
                _sp_mode    = st.session_state.get("_sizing_mode", "Fixed Lots")
                _sp_modekey = ("fixed"   if _sp_mode == "Fixed Lots" else
                               "capital" if "Capital" in _sp_mode else "risk")
                _sp_sl_est  = _pb_ce_ltp * 0.85   # ~15% below entry as preview estimate
                _sp = api_helper.compute_position_size(
                    mode              = _sp_modekey,
                    entry_price       = _pb_ce_ltp,
                    sl_price          = _sp_sl_est,
                    lot_size          = _sp_lotsize,
                    fixed_lots        = int(st.session_state.get("_fixed_lots", 1)),
                    capital_per_trade = float(st.session_state.get("_capital_per_trade", 25_000)),
                    risk_pct          = float(st.session_state.get("_risk_pct", 1.0)),
                    account_capital   = float(st.session_state.get("_account_capital", 5_00_000)),
                )
                st.caption(
                    f"📦 **{_sp['lots']} lot(s)** ({_sp_lotsize}/lot) · "
                    f"Capital: **₹{_sp['capital_required']:,.0f}** "
                    f"(₹{_pb_ce_ltp:.2f} × {_sp['qty']}) · "
                    f"Risk: **₹{_sp['risk_total']:,.0f}** (~15% SL est.)"
                )
            except Exception:
                pass

    with pe_col:
        _pe_ltp_disp = f"₹{_pb_pe_ltp:,.2f} ({_pb_pe_src})" if _pb_pe_ltp else "—"
        st.markdown(
            f"<h4>📉 PE: <code>{_pb_pe_contract}</code> — "
            f"<span style='color:{_pe_col_pb}'>{_pe_ltp_disp}</span> "
            f"<small style='color:#484f58;font-size:0.6rem'>@{_pb_ts}</small></h4>",
            unsafe_allow_html=True)
        if _pb_pe_alert:
            st.error(f"🔥 **{_pb_pe_alert.get('Strategy','?')} TRIGGERED!**")
            p1, p2, p3, p4 = st.columns(4)
            _ltp_now_pe = _pb_pe_ltp or _safe_float(
                str(_pb_pe_alert.get("Current Price", 0)).replace("₹","").replace(",",""))
            p1.metric("LTP",      f"₹{_ltp_now_pe:,.2f}")
            p2.metric("🔴 Entry", str(_pb_pe_alert.get("Entry", "—")))
            p3.metric("🛑 SL",    str(_pb_pe_alert.get("Stop Loss", "—")))
            p4.metric("🎯 TGT",   str(_pb_pe_alert.get("Target", "—")))
            _ep_pe = _safe_float(str(_pb_pe_alert.get("Entry", 0)).replace("₹","").replace(",",""))
            if _ep_pe > 0 and _ltp_now_pe > 0:
                _pnl_pct_pe = (_ltp_now_pe - _ep_pe) / _ep_pe * 100
                _qty_pb_pe = int(_pb_pe_alert.get("_lots", 1) or 1) * int(_pb_pe_alert.get("_lot_size", api_helper.NIFTY_LOT_SIZE) or api_helper.NIFTY_LOT_SIZE)
                _pnl_rs_pe  = (_ltp_now_pe - _ep_pe) * _qty_pb_pe  # v79 FIX: was hardcoded *75 (1 lot)
                _pnl_col_pe = "🟢" if _pnl_pct_pe >= 0 else "🔴"
                st.caption(f"{_pnl_col_pe} P&L: {_pnl_pct_pe:+.2f}%  (₹{_pnl_rs_pe:+,.0f})")
        else:
            _pe_blocked_msg = st.session_state.pop("_pe_signal_blocked", None)
            if _pe_blocked_msg:
                st.warning(_pe_blocked_msg)
            elif _pb_pe_ltp:
                st.info(f"Consolidating: ₹{_pb_pe_ltp:,.2f} ({_pb_pe_src})")
            else:
                st.info("Waiting for PE price...")

        # ── Sizing preview for PE (uses option premium, not NIFTY spot) ──────
        if _pb_pe_ltp and _pb_pe_ltp > 0:
            try:
                _sp_lotsize_pe = int(st.session_state.get("_lot_size", api_helper.NIFTY_LOT_SIZE))
                _sp_mode_pe    = st.session_state.get("_sizing_mode", "Fixed Lots")
                _sp_modekey_pe = ("fixed"   if _sp_mode_pe == "Fixed Lots" else
                                  "capital" if "Capital" in _sp_mode_pe else "risk")
                _sp_sl_est_pe  = _pb_pe_ltp * 0.85
                _sp_pe = api_helper.compute_position_size(
                    mode              = _sp_modekey_pe,
                    entry_price       = _pb_pe_ltp,
                    sl_price          = _sp_sl_est_pe,
                    lot_size          = _sp_lotsize_pe,
                    fixed_lots        = int(st.session_state.get("_fixed_lots", 1)),
                    capital_per_trade = float(st.session_state.get("_capital_per_trade", 25_000)),
                    risk_pct          = float(st.session_state.get("_risk_pct", 1.0)),
                    account_capital   = float(st.session_state.get("_account_capital", 5_00_000)),
                )
                st.caption(
                    f"📦 **{_sp_pe['lots']} lot(s)** ({_sp_lotsize_pe}/lot) · "
                    f"Capital: **₹{_sp_pe['capital_required']:,.0f}** "
                    f"(₹{_pb_pe_ltp:.2f} × {_sp_pe['qty']}) · "
                    f"Risk: **₹{_sp_pe['risk_total']:,.0f}** (~15% SL est.)"
                )
            except Exception:
                pass


# ── Fragment 2: Portfolio MTM ────────────────────────────────────────────────
# Runs every 2 seconds independently. Shows live P&L without any page rerender.
@st.fragment(run_every=2)
def _portfolio_mtm_fragment():
    """Live portfolio metrics — capital used, unrealized P&L, MTM. No page freeze."""
    _ola = st.session_state.get("open_live_alerts", {})
    _n   = len(_ola)
    _cap = _mtm = _unreal = 0.0
    _nw = _nl = 0
    _lot_size = int(st.session_state.get("_lot_size", api_helper.NIFTY_LOT_SIZE))

    for _pc, _pa in _ola.items():
        _ep = _safe_float(_pa.get("Entry", 0))
        _cp = _safe_float(_pa.get("Current Price", _ep))
        if _MC:
            _mp, _ = _MC.get_alert_price(_pc)
            if _mp > 0:
                _cp = _mp
        if _ep > 0 and _cp > max(_ep * 20, 5000):
            _cp = _cp / 100   # paise guard
        if _ep > 0:
            # Use per-alert lot count if stored; fall back to sidebar lot_size setting
            _alert_lots    = int(_pa.get("_lots", 1))
            _alert_lotsize = int(_pa.get("_lot_size", _lot_size))
            _alert_qty     = _alert_lots * _alert_lotsize
            _cap    += _ep * _alert_qty
            _mtm    += _cp * _alert_qty
            _unreal += (_cp - _ep) * _alert_qty
            if _cp >= _ep:
                _nw += 1
            else:
                _nl += 1

    _real = sum(
        _safe_float(str(_h.get("Profit (₹)","0")).replace("₹","").replace(",","").replace("+",""))
        for _h in st.session_state.get("live_alerts", [])
        if _h.get("Status") == "CLOSED"
    )
    _total = _unreal + _real
    _unreal_col = "normal" if _unreal >= 0 else "inverse"
    _total_col  = "normal" if _total  >= 0 else "inverse"

    _pm1, _pm2, _pm3, _pm4, _pm5, _pm6 = st.columns(6)
    _pm1.metric("Open Positions", str(_n),
                delta=f"{_nw}W / {_nl}L" if _n else None)
    _pm2.metric("Capital Used",    f"₹{_cap:,.0f}" if _cap else "₹0")
    _pm3.metric("Live MTM",        f"₹{_mtm:,.0f}" if _mtm else "₹0")
    _pm4.metric("Unrealized P&L",  f"₹{_unreal:+,.0f}",
                delta=f"{(_unreal/_cap*100):+.2f}%" if _cap else None,
                delta_color=_unreal_col)
    _pm5.metric("Realized P&L",    f"₹{_real:+,.0f}" if _real else "₹0")
    _pm6.metric("Total Day P&L",   f"₹{_total:+,.0f}",
                delta_color=_total_col)

    # Market Cache status is shown in System Health (sidebar) — not duplicated here


# ── Fragment 3: ATM Options Radar ────────────────────────────────────────────
# This is the main fix for the grey screen problem.
# Previously: ATM scan → _safe_rerun() → ENTIRE page rebuilt every 2-6s
# Now: ATM scan inside @st.fragment → ONLY this widget rerenders every 3s
#      Tabs, expanders, Guardian panels stay COMPLETELY INTERACTIVE.
#
# Signal generation writes to session_state["_fragment_pending_signal"].
# The auto-pilot main loop picks it up and does the full _register_live_alert().
@st.fragment(run_every=2)   # v78: reduced from 3s -> 2s per request
def _atm_radar_fragment():
    """
    ATM radar + signal display — runs every 3 seconds independently.
    No full-page rerender. No grey screen. No collapsed expanders.
    """
    import api_helper as _ah_frag
    from datetime import timezone as _tz, timedelta as _td

    _ist = datetime.now(_tz(_td(hours=5, minutes=30)))
    _in_mkt = (_ist.weekday() < 5 and
               (_ist.hour > 9 or (_ist.hour == 9 and _ist.minute >= 15)) and
               (_ist.hour < 15 or (_ist.hour == 15 and _ist.minute <= 30)))
    try:
        st.session_state["_atm_fragment_render_count"] = st.session_state.get("_atm_fragment_render_count", 0) + 1
        st.session_state["_last_atm_fragment_ts"] = time.time()
    except Exception:
        pass

    # Timed fragments must stay fragment-local. Record heartbeat timing for
    # diagnostics, but do not request or trigger a full-page rerun here.
    if st.session_state.get("auto_pilot_active", False):
        try:
            import time as _hb_t
            _hb_gap = float(st.session_state.get("_engine_hb_secs", 4)) if _in_mkt else 30.0
            _last_hb = st.session_state.get("_engine_hb_frag_ts", 0.0)
            if (_hb_t.time() - _last_hb) > _hb_gap:
                st.session_state["_engine_hb_frag_ts"] = _hb_t.time()
                _safe_rerun(min_gap=max(1.8, _hb_gap - 0.25), channel="engine_heartbeat")
        except Exception:
            pass

    # Read user settings from session_state (set in sidebar, persists across fragment runs)
    _user_input = st.session_state.get("_selected_asset", "NIFTY 50")
    _sel_tf     = st.session_state.get("_selected_tf", "5m")
    _spot_val   = (_MC.get("spot_price", 0) if _MC else 0) or (
        _safe_float(st.session_state.top_tickers.get("NIFTY", "0").replace("₹","").replace(",","")))

    if not _in_mkt:
        st.markdown("### 🎯 ATM Options Radar *(market closed)*")
        st.caption(f"Market opens at 09:15 IST. Last NIFTY spot: ₹{_spot_val:,.2f}")
        return

    st.markdown("### 🎯 ATM Options Radar")

    if _spot_val <= 0:
        st.caption("⏳ Waiting for NIFTY spot price from market cache...")
        return

    try:
        _ce_t, _pe_t = _ah_frag.get_atm_options(_user_input, _spot_val)
        # v79 FIX: cache so the main flow (line ~4092) does not redundantly
        # recompute + re-log the identical ATM calculation on its own,
        # irregular full-rerun cadence. See get_atm_options() in api_helper.py
        # for the duplicated [ATM] log lines this was causing.
        import time as _atm_cache_t
        st.session_state["_atm_radar_ce"] = _ce_t
        st.session_state["_atm_radar_pe"] = _pe_t
        st.session_state["_atm_radar_ts"] = _atm_cache_t.time()
    except Exception:
        st.caption("⚠ ATM options unavailable — check Refresh Token Map")
        return

    if not _ce_t or not _pe_t:
        st.caption("⚠ ATM options not found — use 🗂️ Refresh Token Map in sidebar")
        return

    # Live prices from market_cache (zero API calls)
    _ce_ltp = _MC.get("ce_ltp", 0) if _MC else 0
    _pe_ltp = _MC.get("pe_ltp", 0) if _MC else 0
    _src_ce = _MC.get("ce_src", "—") if _MC else "—"
    _src_pe = _MC.get("pe_src", "—") if _MC else "—"

    # Quick signal check from session_state (computed by main flow)
    _live_sig = st.session_state.get("_last_atm_signal", {})
    _sig_text = _live_sig.get("signal", "")
    _sig_strat = _live_sig.get("strategy", "")
    _signals_count = _live_sig.get("signals_count", 0)
    _min_signals = st.session_state.get("_min_signals", 3)

    # ── Display CE/PE cards — reads from session_state (set by main flow) ──
    # The main flow computes ATM contracts and stores prices in session_state.
    # The fragment reads these and re-renders every 3 seconds with a LIVE timestamp.
    # Previously: prices came from market_cache ce_ltp/pe_ltp which was based on
    # the cache's own ATM target — now using contract-specific session_state prices.
    # v75 FIX: prefer the freshly-computed _ce_t/_pe_t (recalculated from the
    # LIVE spot price on every 3s fragment cycle) over the session_state cached
    # value, which is only updated by the slower main flow. Previously this used
    # session_state.get(..., _ce_t) — meaning if a cached value was PRESENT it
    # always won, even when stale. That mismatch (fragment recalculates ATM
    # instantly on spot moves; main flow lags behind) was the second contributor
    # to the "stuck strike" bug: contract selection itself could lag even when
    # the fragment's own container was rendering correctly.
    _ss_ce_contract = _ce_t or st.session_state.get("_atm_ce_contract", "")
    _ss_pe_contract = _pe_t or st.session_state.get("_atm_pe_contract", "")
    _ss_ce_ltp      = st.session_state.get("_atm_ce_ltp", 0) or _ce_ltp
    _ss_pe_ltp      = st.session_state.get("_atm_pe_ltp", 0) or _pe_ltp
    _ss_ce_src      = st.session_state.get("_atm_ce_src", _src_ce)
    _ss_pe_src      = st.session_state.get("_atm_pe_src", _src_pe)

    # ── Get freshest price via WebSocket directly ────────────────────────────
    # Reading _MC.get("ce_ltp") was unreliable: it's keyed to _data["ce_target"]
    # which could be stale after an ATM shift. Instead, read from LIVE_FEED which
    # is a direct symbol→price dict updated on every WebSocket tick.
    try:
        from api_helper import LIVE_FEED as _LF
        _ws_ce = _LF.get_price(_ss_ce_contract) if _ss_ce_contract else None
        _ws_pe = _LF.get_price(_ss_pe_contract) if _ss_pe_contract else None
        if _ws_ce and _ws_ce > 0:
            _ss_ce_ltp = _ws_ce
            _ss_ce_src = "WS"
        elif _MC:  # fallback to cache
            _mc_ce = _MC.get("ce_ltp", 0)
            if _mc_ce > 0:
                _ss_ce_ltp = _mc_ce
                _ss_ce_src = _MC.get("ce_src", _ss_ce_src)
        if _ws_pe and _ws_pe > 0:
            _ss_pe_ltp = _ws_pe
            _ss_pe_src = "WS"
        elif _MC:
            _mc_pe = _MC.get("pe_ltp", 0)
            if _mc_pe > 0:
                _ss_pe_ltp = _mc_pe
                _ss_pe_src = _MC.get("pe_src", _ss_pe_src)
    except Exception:
        pass  # WebSocket not available — use session_state values

    _now_ts    = datetime.now().strftime("%H:%M:%S")
    _fc, _fp   = st.columns(2)

    # Compute price ages for freshness display
    try:
        from api_helper import LIVE_FEED as _LF2
        _ce_age = _LF2.get_price_age(_ss_ce_contract) if _ss_ce_contract else 999
        _pe_age = _LF2.get_price_age(_ss_pe_contract) if _ss_pe_contract else 999
    except Exception:
        _ce_age = _pe_age = 999

    # Color: green=fresh WS, orange=REST/recent, red=stale
    def _price_color(ltp, age):
        if ltp <= 0:    return "#6e7681"
        if age < 5:     return "#34d399"  # green — WS fresh
        if age < 30:    return "#f59e0b"  # orange — REST or slightly stale
        return "#f87171"                   # red — stale

    def _age_str(age):
        if age < 5:   return "WS"
        if age < 60:  return f"STALE {age:.0f}s"
        return f"STALE {age/60:.0f}m"

    _ce_color = _price_color(_ss_ce_ltp, _ce_age)
    _pe_color = _price_color(_ss_pe_ltp, _pe_age)

    with _fc:
        _ce_disp = f"₹{_ss_ce_ltp:.2f}" if _ss_ce_ltp else "—"
        _ce_src_disp = _age_str(_ce_age) if _ss_ce_src in ("WS","REST") else _ss_ce_src
        st.markdown(
            f'<div style="background:#0d1117;border:1px solid {_ce_color}40;'
            f'border-radius:6px;padding:8px 12px">'
            f'<span style="font-size:0.65rem;color:#6e7681">CE: '
            f'<b style="color:#e6edf3">`{_ss_ce_contract}`</b></span><br>'
            f'<span style="font-size:1.1rem;font-weight:700;color:{_ce_color}">'
            f'{_ce_disp}</span> '
            f'<span style="font-size:0.6rem;color:{_ce_color}">({_ce_src_disp})</span>'
            f'<span style="font-size:0.55rem;color:#484f58"> @{_now_ts}</span>'
            f'</div>',
            unsafe_allow_html=True
        )

    with _fp:
        _pe_disp = f"₹{_ss_pe_ltp:.2f}" if _ss_pe_ltp else "—"
        _pe_src_disp = _age_str(_pe_age) if _ss_pe_src in ("WS","REST") else _ss_pe_src
        st.markdown(
            f'<div style="background:#0d1117;border:1px solid {_pe_color}40;'
            f'border-radius:6px;padding:8px 12px">'
            f'<span style="font-size:0.65rem;color:#6e7681">PE: '
            f'<b style="color:#e6edf3">`{_ss_pe_contract}`</b></span><br>'
            f'<span style="font-size:1.1rem;font-weight:700;color:{_pe_color}">'
            f'{_pe_disp}</span> '
            f'<span style="font-size:0.6rem;color:{_pe_color}">({_pe_src_disp})</span>'
            f'<span style="font-size:0.55rem;color:#484f58"> @{_now_ts}</span>'
            f'</div>',
            unsafe_allow_html=True
        )

    # ── Market Data Freshness Row ─────────────────────────────────────────────
    # Shows exact tick ages — immediately exposes stale WS data before it causes
    # wrong entry prices, stuck health scores, or incorrect signal generation.
    try:
        from api_helper import LIVE_FEED as _LF_fresh
        _spot_age_f = (_MC.get("spot_age_secs", 999) or 999) if _MC else 999
        _ce_age_f   = _LF_fresh.get_price_age(_ss_ce_contract) if _ss_ce_contract else 999
        _pe_age_f   = _LF_fresh.get_price_age(_ss_pe_contract) if _ss_pe_contract else 999

        def _freshness_badge(label: str, age: float) -> str:
            if age < 2:    icon, col = "⚡", "#34d399"   # ultra-fresh
            elif age < 5:  icon, col = "🟢", "#34d399"   # fresh
            elif age < 15: icon, col = "🟡", "#f59e0b"   # slightly stale
            else:          icon, col = "🔴", "#f87171"   # stale ⚠
            age_s = (f"{age:.1f}s" if age < 60 else
                     f"{age/60:.0f}m" if age < 3600 else "—")
            warn = " ⚠ STALE" if age > 10 else ""
            return (f'<span style="margin-right:14px;font-size:0.68rem">'
                    f'{icon} <span style="color:#6e7681">{label}:</span>'
                    f' <b style="color:{col}">{age_s}{warn}</b></span>')

        st.markdown(
            f'<div style="background:#0d1117;border:1px solid #21262d;'
            f'border-radius:4px;padding:4px 10px;margin:4px 0;display:flex;align-items:center">'
            f'{_freshness_badge("Spot", _spot_age_f)}'
            f'{_freshness_badge("CE", _ce_age_f)}'
            f'{_freshness_badge("PE", _pe_age_f)}'
            f'<span style="margin-left:auto;font-size:0.58rem;color:#484f58">tick freshness</span>'
            f'</div>',
            unsafe_allow_html=True
        )
    except Exception:
        pass

    # ── Signal banner ──────────────────────────────────────────────────────
    if _sig_text:
        _is_buy  = "BUY" in _sig_text.upper()
        _is_watch = "WATCH" in _sig_text.upper()
        _banner_col = "#34d399" if _is_buy else "#f59e0b" if _is_watch else "#6e7681"
        _short_sig = _sig_text[:120] + ("…" if len(_sig_text) > 120 else "")
        st.markdown(
            f'<div style="background:{_banner_col}18;border-left:3px solid {_banner_col};'
            f'padding:6px 12px;border-radius:0 4px 4px 0;margin:8px 0">'
            f'<span style="color:{_banner_col};font-size:0.78rem">'
            f'{"🟢" if _is_buy else "👀"} <b>{_sig_strat}</b> — {_short_sig}'
            f'</span></div>',
            unsafe_allow_html=True
        )

        # If a BUY signal has enough confirmation, flag it for the main flow to register
        if _is_buy and _signals_count >= _min_signals:
            _existing = st.session_state.get("_fragment_pending_signal")
            if not _existing:
                st.session_state["_fragment_pending_signal"] = dict(_live_sig)
                try:
                    _FRAGMENT_AUDIT_STATE["last_queue_ts"] = datetime.now().strftime("%H:%M:%S")
                    _FRAGMENT_AUDIT_STATE["last_contract"] = str(_live_sig.get("contract", ""))
                    _FRAGMENT_AUDIT_STATE["last_strategy"] = str(_live_sig.get("strategy", ""))
                    _FRAGMENT_AUDIT_STATE["last_action"] = str(_live_sig.get("action", ""))
                    _FRAGMENT_AUDIT_STATE["last_status"] = "queued"
                    _FRAGMENT_AUDIT_STATE["last_reason"] = ""
                    _FRAGMENT_AUDIT_STATE["last_detail"] = _signal_audit_summary(_live_sig)
                    _feature_log(
                        "fragment_queue",
                        "queued",
                        _signal_audit_summary(_live_sig),
                        contract=str(_live_sig.get("contract", "")),
                        strategy=str(_live_sig.get("strategy", "")),
                    )
                    _log(f"[FragmentQueue] queued {_signal_audit_summary(_live_sig)}")
                except Exception:
                    pass

    # ── Near-threshold ping every 5s → forces main page rerun → strategy engine runs
    if api_helper.is_market_hours() and _ss_ce_ltp > 0:
        try:
            import time as _t_frag
            if (_t_frag.time() - st.session_state.get("_frag_signal_ts", 0)) > 5.0:
                st.session_state["_frag_signal_ts"] = _t_frag.time()
                _frag_bc   = st.session_state.get("_live_strategy_signal", {}).get("buy_count", 0)
                _frag_thr  = st.session_state.get("_live_strategy_signal", {}).get("alert_threshold", 3)
                _frag_auto = st.session_state.get("auto_pilot_active", False)
                _frag_open = bool(st.session_state.get("open_live_alerts", {}))
                _frag_pend = bool(st.session_state.get("_auto_register_signal"))
                if _frag_bc >= 1 and not _frag_open and _frag_auto and not _frag_pend:
                    st.session_state["_last_near_threshold_fragment_ts"] = _t_frag.time()
        except Exception:
            pass

    # ── ATM Premium Ladder ────────────────────────────────────────────────────
    try:
        from api_helper import build_premium_ladder, LIVE_FEED as _LF_ldr
        _ladder = build_premium_ladder(
            ce_target=_ss_ce_contract, pe_target=_ss_pe_contract,
            live_feed=_LF_ldr, strike_step=50, n_each_side=2,
        )
        _migration  = _ladder.get("migration", {})
        _bull_bonus = _migration.get("bull_bonus", 0)
        st.session_state["_ladder_bull_bonus"] = _bull_bonus
        st.session_state["_premium_ladder"]    = _ladder

        _ce_ldr = _ladder.get("CE", {})
        _pe_ldr = _ladder.get("PE", {})
        _lbls   = ["ATM-2", "ATM-1", "ATM", "ATM+1", "ATM+2"]
        _has_ce = any(_ce_ldr.get(l, (0,999))[0] > 0 for l in _lbls)
        _has_pe = any(_pe_ldr.get(l, (0,999))[0] > 0 for l in _lbls)

        if _has_ce or _has_pe:
            st.markdown("**📊 ATM Premium Ladder**")

            # Header row
            _hcols = st.columns([1.4, 1, 1, 1.2, 1, 1])
            _hcols[0].markdown(
                '<span style="font-size:0.65rem;color:#6e7681">Strike</span>',
                unsafe_allow_html=True)
            for _hi, _lbl in enumerate(_lbls):
                _is_atm = _lbl == "ATM"
                _hcols[_hi+1].markdown(
                    f'<div style="text-align:center;font-size:0.65rem;'
                    f'color:{"#58a6ff" if _is_atm else "#6e7681"};'
                    f'font-weight:{"700" if _is_atm else "400"}">'
                    f'{"[" if _is_atm else ""}{_lbl}{"✦]" if _is_atm else ""}'
                    f'</div>', unsafe_allow_html=True)

            # CE row
            _rcols = st.columns([1.4, 1, 1, 1.2, 1, 1])
            _rcols[0].markdown(
                '<span style="font-size:0.7rem;color:#34d399;font-weight:600">📈 CE</span>',
                unsafe_allow_html=True)
            _atm_ce_p = _ce_ldr.get("ATM",(0,999))[0]
            for _ri, _lbl in enumerate(_lbls):
                _p, _a = _ce_ldr.get(_lbl, (0, 999))
                _is_atm = _lbl == "ATM"
                if _p > 0 and _atm_ce_p > 0:
                    _pct = (_p / _atm_ce_p - 1) * 100
                    _pct_str = f"<br><span style=\'font-size:0.55rem;color:#6e7681\'>{_pct:+.0f}%</span>"
                else:
                    _pct_str = ""
                _col = "#34d399" if _a < 5 else "#f59e0b" if _a < 30 else "#6e7681"
                _rcols[_ri+1].markdown(
                    f'<div style="text-align:center;font-size:0.78rem;color:{_col};'
                    f'font-weight:{"700" if _is_atm else "400"}">'
                    f'{"₹" + f"{_p:.0f}" if _p > 0 else "—"}{_pct_str}</div>',
                    unsafe_allow_html=True)

            # PE row
            _pcols = st.columns([1.4, 1, 1, 1.2, 1, 1])
            _pcols[0].markdown(
                '<span style="font-size:0.7rem;color:#f59e0b;font-weight:600">📉 PE</span>',
                unsafe_allow_html=True)
            _atm_pe_p = _pe_ldr.get("ATM",(0,999))[0]
            for _pi, _lbl in enumerate(_lbls):
                _p, _a = _pe_ldr.get(_lbl, (0, 999))
                _is_atm = _lbl == "ATM"
                if _p > 0 and _atm_pe_p > 0:
                    _pct = (_p / _atm_pe_p - 1) * 100
                    _pct_str = f"<br><span style=\'font-size:0.55rem;color:#6e7681\'>{_pct:+.0f}%</span>"
                else:
                    _pct_str = ""
                _col = "#f59e0b" if _a < 5 else "#f87171" if _a < 30 else "#6e7681"
                _pcols[_pi+1].markdown(
                    f'<div style="text-align:center;font-size:0.78rem;color:{_col};'
                    f'font-weight:{"700" if _is_atm else "400"}">'
                    f'{"₹" + f"{_p:.0f}" if _p > 0 else "—"}{_pct_str}</div>',
                    unsafe_allow_html=True)

            # Verdict row
            _mig_sum = _migration.get("summary","")
            _m_col   = "#34d399" if _bull_bonus > 5 else "#f87171" if _bull_bonus < -5 else "#6e7681"
            _m_icon  = "📈 Bullish Expansion" if _bull_bonus > 5 else "📉 Bearish Expansion" if _bull_bonus < -5 else "⚖️ Neutral"
            st.markdown(
                f'<div style="background:#0d1117;border:1px solid {_m_col}40;'
                f'border-radius:4px;padding:4px 10px;margin-top:2px;font-size:0.68rem;'
                f'color:{_m_col}">'
                f'Ladder Verdict: <b>{_m_icon}</b>'
                + (f' &nbsp;|&nbsp; BullScore <b>{_bull_bonus:+d}</b>' if _bull_bonus != 0 else "")
                + (f' &nbsp;|&nbsp; {_mig_sum}' if _mig_sum and _mig_sum != "Neutral ladder" else "")
                + f'</div>', unsafe_allow_html=True)
    except Exception:
        pass


tab1, tab2, tab3, tab4, tab5, tab6 = st.tabs(["🖥️ LIVE CONTROL", "📊 CHART", "🕰️ BACKTESTER", "🧠 MARKET INTEL", "🧪 SIMULATOR", "🧬 STRATEGY ENGINE"])


# ══════════════════════════════════════════════════════════════════════════════
# TAB 1 — LIVE CONTROL
# ══════════════════════════════════════════════════════════════════════════════
with tab1:
    cs = api_helper.get_connection_status()

    # ── Process pending fragment signal FIRST (before any display) ─────────
    # _auto_register_signal is set by the auto-pilot when the ATM fragment
    # detects a confirmed BUY. We consume it HERE so all stages run in one pass:
    # DB → Session → Guardian → Telegram. Without this, session_state was never
    # updated (UUID trace showed DB=✅, Session=—, Guardian=—, Telegram=—).
    if st.session_state.get("_auto_register_signal"):
        _pending_reg = st.session_state.pop("_auto_register_signal")
        try:
            _pr_contract = _pending_reg.get("contract", "")
            _pr_strategy = _pending_reg.get("strategy", "")
            if alerts_paused():
                _feature_log("auto_register", "paused", "desktop shutdown in progress", contract=_pr_contract, strategy=_pr_strategy)
                _log(f"[AutoRegister] paused during shutdown | {_signal_audit_summary(_pending_reg)}")
            elif not _pr_contract:
                _feature_log("auto_register", "dropped", "missing contract", strategy=_pr_strategy)
                _log(f"[AutoRegister] dropped missing contract | {_signal_audit_summary(_pending_reg)}")
            elif api_helper.is_contract_open_today(_pr_contract):
                _FRAGMENT_AUDIT_STATE["last_consume_ts"] = datetime.now().strftime("%H:%M:%S")
                _FRAGMENT_AUDIT_STATE["last_contract"] = _pr_contract
                _FRAGMENT_AUDIT_STATE["last_strategy"] = _pr_strategy
                _FRAGMENT_AUDIT_STATE["last_action"] = str(_pending_reg.get("action", ""))
                _FRAGMENT_AUDIT_STATE["last_status"] = "consume_skipped_open"
                _FRAGMENT_AUDIT_STATE["last_reason"] = "contract already open today"
                _FRAGMENT_AUDIT_STATE["last_detail"] = _signal_audit_summary(_pending_reg)
                _feature_log("auto_register", "skipped_open", _signal_audit_summary(_pending_reg), contract=_pr_contract, strategy=_pr_strategy)
                _log(f"[AutoRegister] skipped already-open contract={_pr_contract} | {_signal_audit_summary(_pending_reg)}")
            else:
                _FRAGMENT_AUDIT_STATE["last_consume_ts"] = datetime.now().strftime("%H:%M:%S")
                _FRAGMENT_AUDIT_STATE["last_contract"] = _pr_contract
                _FRAGMENT_AUDIT_STATE["last_strategy"] = _pr_strategy
                _FRAGMENT_AUDIT_STATE["last_action"] = str(_pending_reg.get("action", ""))
                _FRAGMENT_AUDIT_STATE["last_status"] = "consuming"
                _FRAGMENT_AUDIT_STATE["last_reason"] = ""
                _FRAGMENT_AUDIT_STATE["last_detail"] = _signal_audit_summary(_pending_reg)
                _feature_log("auto_register", "consuming", _signal_audit_summary(_pending_reg), contract=_pr_contract, strategy=_pr_strategy)
                _log(f"[AutoRegister] consuming {_signal_audit_summary(_pending_reg)}")
                _reg_signal, _reg_analysis, _reg_df, _price_src = _resolve_fragment_registration_context(_pending_reg)
                _reg_ok = _register_live_alert(
                    _pr_contract,
                    _pr_strategy,
                    _reg_signal,
                    _reg_analysis,
                    min_acc=int(st.session_state.get("_min_accuracy_filter", 70) or 0),
                    df_for_conditions=_reg_df,
                )
                _FRAGMENT_AUDIT_STATE["last_result_ts"] = datetime.now().strftime("%H:%M:%S")
                _FRAGMENT_AUDIT_STATE["last_status"] = "registered" if _reg_ok else "blocked"
                _FRAGMENT_AUDIT_STATE["last_reason"] = "" if _reg_ok else _LAST_REJECTION_REASON.get(_pr_contract, "registration returned False")
                _FRAGMENT_AUDIT_STATE["last_detail"] = f"df_rows={len(_reg_df)} price_src={_price_src}"
                _feature_log(
                    "auto_register",
                    "registered" if _reg_ok else "blocked",
                    f"df_rows={len(_reg_df)} price_src={_price_src}"
                    + (f" reason={_LAST_REJECTION_REASON.get(_pr_contract, '')}" if not _reg_ok else ""),
                    contract=_pr_contract,
                    strategy=_pr_strategy,
                )
                _log(
                    f"[AutoRegister] result={_reg_ok} contract={_pr_contract} "
                    f"df_rows={len(_reg_df)} price_src={_price_src}"
                )
        except Exception as _pre:
            _log_exc("AutoRegister", _pre, f"contract={_pending_reg.get('contract','?')}")

    # ══════════════════════════════════════════════════════════════════════
    # PORTFOLIO MTM — live fragment (rerenders every 2s without page freeze)
    # ══════════════════════════════════════════════════════════════════════
    _portfolio_mtm_fragment()

    # ── State Recovery safety net: if session is empty but DB has records ────
    # Handles the case where session_state.open_live_alerts is empty after a
    # page refresh or browser reconnect, but the DB has today's open alerts.
    # Also handles the Watchdog-started-Guardian scenario: Guardian runs, sends
    # Telegram, but UI table is empty because State Recovery missed the record.
    if not st.session_state.get("open_live_alerts"):
        _db_check = api_helper.load_open_live_alerts(today_only=True)
        if _db_check:
            _active = {c: a for c, a in _db_check.items()
                       if a.get("Status") not in ("CLOSED", "EXITED")}
            if _active:
                st.session_state.open_live_alerts = _active
                _log(f"[Recovery] Restored {len(_active)} alert(s) from DB into session")
                # Also ensure Guardians are running for recovered alerts
                if GUARDIAN_AVAILABLE:
                    _gm_rec = get_or_create_manager()
                    for _rc, _ra in _active.items():
                        if not _gm_rec.get_guardian_status(_rc):
                            try:
                                _entry_rec = _safe_float(
                                    str(_ra.get("Entry", 0)).replace("₹","").replace(",",""))
                                if _entry_rec > 0:
                                    _gm_rec.start_guardian(
                                        contract               = _rc,
                                        entry_price            = _entry_rec,
                                        entry_snapshot         = _ra.get("Entry Snapshot", {}),
                                        strategy               = _ra.get("Strategy", ""),
                                        lots                   = int(_ra.get("_lots", 1)),
                                        lot_size               = int(_ra.get("_lot_size", api_helper.NIFTY_LOT_SIZE)),
                                        opposite_contract      = "",
                                        target_price           = _safe_float(str(_ra.get("Target",0)).replace("₹","").replace(",","")),
                                        partial_booking_enabled= bool(st.session_state.get("_partial_booking_enabled", True)),
                                        partial_booking_pct    = int(st.session_state.get("_partial_booking_pct", 50)),
                                        authority_mode    = bool(st.session_state.get("_authority_mode_global", False)),
                                        manual_override   = (st.session_state.get("_authority_trade_overrides", {}) or {}).get(_rc),
                                        restored_authority_state = _authority_restored_trade_state(_rc),
                                    )
                                    _log(f"[Recovery] Guardian started for recovered alert: {_rc}")
                            except Exception as _ge:
                                _log_exc("Recovery.Guardian", _ge, _rc)

    # ── Sync open alert contracts to market_cache watch list ─────────────────
    # market_cache tracks prices for each open alert contract separately.
    # Without this sync, alert_prices for non-ATM contracts stays empty.
    if _MC:
        try:
            _open_contracts = list(st.session_state.get("open_live_alerts", {}).keys())
            _MC.set_watch_contracts(_open_contracts)
        except Exception:
            pass

    _ola_port  = st.session_state.get("open_live_alerts", {})
    _hist_port = st.session_state.get("live_alerts", [])

    # These are still needed for other tab1 logic (Guardian, alert cards)
    _n_open     = len(_ola_port)
    _cap_used   = 0.0     # entry_price × lot_size for each open position
    _live_mtm   = 0.0     # current_price × lot_size
    _unreal_pnl = 0.0
    _n_winning  = 0
    _n_losing   = 0
    _lot_size   = 75      # NIFTY standard lot size

    for _pc, _pa in _ola_port.items():
        _ep  = _safe_float(_pa.get("Entry", 0))
        _cp  = _safe_float(_pa.get("Current Price", _ep))

        # If market cache has fresher price, use it
        if _MC:
            _mc_p, _mc_s = _MC.get_alert_price(_pc)
            if _mc_p > 0:
                _cp = _mc_p

        # ── Sanity guard: option prices should be < ₹10,000 ──────────────
        # If _cp is in paise instead of rupees (e.g. 15340 instead of 153.40),
        # the P&L calculation produces lakh-level errors.
        # Rule: option LTP is never more than 20× the entry price or > ₹5,000.
        if _ep > 0 and _cp > max(_ep * 20, 5000):
            _cp = _cp / 100  # correct paise→rupee if slipped through

        if _ep > 0:
            _cap_used   += _ep * _lot_size
            _live_mtm   += _cp * _lot_size
            _unreal_pnl += (_cp - _ep) * _lot_size
            if _cp >= _ep:
                _n_winning += 1
            else:
                _n_losing  += 1

    # Compute today's realized P&L from closed alerts
    _real_pnl   = 0.0
    _n_closed   = 0
    for _ha in _hist_port:
        _ep_h  = _safe_float(str(_ha.get("Entry","₹0")).replace("₹","").replace(",",""))
        _ex_h  = _safe_float(str(_ha.get("Exit","₹0")).replace("₹","").replace(",",""))
        if _ep_h > 0 and _ex_h > 0:
            _real_pnl += (_ex_h - _ep_h) * _lot_size
            _n_closed += 1

    _total_pnl = _unreal_pnl + _real_pnl

    # Portfolio metrics are rendered by _portfolio_mtm_fragment() above.
    # Removed the duplicate inline render block — it was causing double metrics
    # and the .__class__ expression was triggering Streamlit's magic display mode.
    if _n_open > 0 or _n_closed > 0:
        st.divider()

    # ── Market Cache status indicator ────────────────────────────────────
    if _MC:
        _mc_data     = _MC.get_all()
        _mc_last     = _mc_data.get("last_update")
        _mc_age      = (datetime.now() - _mc_last).total_seconds() if _mc_last else 999
        _mc_running  = _MC.is_running
        _mc_refreshes = _mc_data.get("refresh_count", 0)
        if _mc_running and _mc_age < 10:
            st.markdown(
                f'<div style="font-size:0.65rem;color:#34d399;text-align:right;'
                f'padding-bottom:2px">⚡ Market Cache LIVE — updated {_mc_age:.0f}s ago '
                f'({_mc_refreshes} refreshes, background thread)</div>',
                unsafe_allow_html=True
            )
        elif _mc_running:
            st.markdown(
                f'<div style="font-size:0.65rem;color:#f59e0b;text-align:right;'
                f'padding-bottom:2px">⚠️ Market Cache SLOW — last update {_mc_age:.0f}s ago</div>',
                unsafe_allow_html=True
            )

    # ── Connection banner ──────────────────────────────────────────────────────
    if cs.get("state") != "connected":
        st.error(
            f"**🔴 API Not Connected — {cs.get('message','')}**  \n"
            f"Error: `{cs.get('error','unknown')}`  \n"
            "Use the **🔌 Test Connection Now** button in the sidebar to diagnose.",
            icon="🚫",
        )
        # Show full API log here too
        logs = api_helper.get_retry_logs(30)
        if logs:
            with st.expander("📋 Full API Log (last 30 entries)", expanded=True):
                for line in logs:
                    color = ("#34d399" if any(x in line for x in ["SUCCESS","OK","saved","got "]) else
                             "#f87171" if any(x in line for x in ["Error","FAILED","Exception","failed"]) else
                             "#fbbf24")
                    st.markdown(
                        f'<div style="font-size:0.74rem;font-family:JetBrains Mono,monospace;color:{color};padding:1px 0">{line}</div>',
                        unsafe_allow_html=True,
                    )

    st.markdown(f"### ⚡ Live Strategy Matrix — `{user_input}`")

    # ── System Telemetry Strip ──────────────────────────────────────────────
    # Tick freshness / cache age / refresh latency, all surfaced from data
    # MarketCache already tracks internally — nothing new being measured,
    # just made visible so staleness or slowdowns show up immediately
    # instead of only being discoverable by reading the API log.
    try:
        from market_cache import get_market_cache as _get_mc_diag
        _diag = _get_mc_diag().get_diagnostics()
        if _diag:
            _age_s = _diag.get("cache_age_seconds")
            _lat_ms = _diag.get("refresh_latency_ms", 0.0)
            _age_col = ("#34d399" if _age_s is not None and _age_s < 3
                        else "#f59e0b" if _age_s is not None and _age_s < 10
                        else "#f87171")
            _lat_col = "#34d399" if _lat_ms < 500 else "#f59e0b" if _lat_ms < 2000 else "#f87171"
            _age_str = f"{_age_s:.1f}s ago" if _age_s is not None else "—"
            st.markdown(
                f'<div style="display:flex;gap:18px;font-size:0.72rem;color:#8b949e;'
                f'margin-bottom:8px">'
                f'<span>🔄 <b style="color:{_age_col}">Cache: {_age_str}</b></span>'
                f'<span>⚡ <b style="color:{_lat_col}">Refresh: {_lat_ms:.0f}ms</b></span>'
                f'<span>🔁 Cycles: {_diag.get("refresh_count", 0)}</span>'
                f'</div>', unsafe_allow_html=True
            )
    except Exception:
        pass

    if st.session_state.auto_pilot_active:

        # ── Fetch spot data ────────────────────────────────────────────────────
        fetch_days = 15 if selected_timeframe in ("1m","3m","5m") else 30
        spot_snapshot = api_helper.read_live_strategy_candles(
            user_input,
            timeframe_key=selected_timeframe,
            days=fetch_days,
            reader="live_control",
        )
        spot_df = spot_snapshot.get("dataframe", pd.DataFrame())
        _last_ts = spot_snapshot.get("latest_candle_ts")
        _staleness_min = ((spot_snapshot.get("age_sec") or 0) / 60) if _last_ts is not None else 0
        _strategy_generation = int(spot_snapshot.get("candle_generation", spot_snapshot.get("generation", 0)) or 0)
        _tick_generation = int(spot_snapshot.get("tick_generation", 0) or 0)
        _strategy_status = spot_snapshot.get("status", "UNKNOWN")
        _recovery_status = spot_snapshot.get("recovery_status", "UNKNOWN")
        _block_new_alerts = bool(spot_snapshot.get("block_alerts", False))
        _expected_latest_closed_ts = spot_snapshot.get("expected_latest_feed_ts") or spot_snapshot.get("expected_latest_closed_ts")
        _expected_session_final_ts = spot_snapshot.get("expected_session_final_ts")
        _market_phase = spot_snapshot.get("market_phase", "UNKNOWN")
        _lag_sec = spot_snapshot.get("lag_sec")
        if not spot_df.empty and _strategy_status not in ("HEALTHY", "RECOVERED"):
            _status_lines = [f"Status: `{_strategy_status}`", f"Recovery: `{_recovery_status}`", f"Market phase: `{_market_phase}`"]
            if _last_ts is not None:
                _status_lines.append(f"Latest candle: `{_last_ts}`")
            if _expected_latest_closed_ts is not None and _market_phase == "OPEN":
                _status_lines.append(f"Expected candle: `{_expected_latest_closed_ts}`")
            if _expected_session_final_ts is not None and _market_phase != "OPEN":
                _status_lines.append(f"Expected session-final candle: `{_expected_session_final_ts}`")
            if _lag_sec is not None:
                _status_lines.append(f"Lag: `{_lag_sec:.0f}s`")
            _status_text = "  \n".join(_status_lines)
            if _strategy_status in ("MARKET_CLOSED", "PREOPEN_READY", "PREVIOUS_SESSION_COMPLETE"):
                st.info(
                    f"Market closed — last session data available.  \n{_status_text}",
                    icon="🌙",
                )
            elif _strategy_status == "DEGRADED_LAG":
                st.info(
                    f"Strategy input is slightly behind the latest closed candle.  \n{_status_text}",
                    icon="ℹ️",
                )
            else:
                st.warning(
                    f"Strategy input is stale and new BUY/SELL alerts are blocked until recovery succeeds.  \n{_status_text}",
                    icon="🕐",
                )

        if spot_df.empty:
            if _recovery_status in ("RECOVERY_QUEUED", "SYNCING"):
                st.info(
                    f"Historical candle recovery is running in the background for `{user_input}` [{selected_timeframe}].",
                    icon="🔄",
                )
            else:
                fetch_days = 15 if selected_timeframe in ("1m","3m","5m") else 30
                # Startup bootstrap can still perform a blocking fetch when no
                # snapshot exists yet, but steady-state stale recovery now runs
                # asynchronously inside api_helper.read_live_strategy_candles().
                with st.spinner(f"Fetching {fetch_days}d of {selected_timeframe} data for {user_input}..."):
                    ok, msg = api_helper.fetch_and_save_historical_data(
                        user_input, timeframe_key=selected_timeframe, days=fetch_days
                    )
                    if not ok:
                        st.warning(f"Fetch warning: {msg}")
                spot_snapshot = api_helper.get_candle_snapshot(
                    user_input, timeframe_key=selected_timeframe, source="live_control:fallback_sync"
                )
                spot_df = spot_snapshot.get("dataframe", pd.DataFrame())
                _last_ts = spot_snapshot.get("latest_candle_ts")
                _staleness_min = ((spot_snapshot.get("age_sec") or 0) / 60) if _last_ts is not None else 0
                _strategy_generation = int(spot_snapshot.get("candle_generation", spot_snapshot.get("generation", 0)) or 0)
                _tick_generation = int(spot_snapshot.get("tick_generation", 0) or 0)
                _strategy_status = spot_snapshot.get("status", "UNKNOWN")
                _recovery_status = spot_snapshot.get("recovery_status", "UNKNOWN")
                _block_new_alerts = bool(spot_snapshot.get("block_alerts", False))
                _expected_latest_closed_ts = spot_snapshot.get("expected_latest_feed_ts") or spot_snapshot.get("expected_latest_closed_ts")
                _expected_session_final_ts = spot_snapshot.get("expected_session_final_ts")
                _market_phase = spot_snapshot.get("market_phase", "UNKNOWN")
                _lag_sec = spot_snapshot.get("lag_sec")

        # ── Data freshness check — warn if DB data is stale ────────────────────
        if False and not spot_df.empty:
            _last_ts = spot_df.index[-1] if hasattr(spot_df.index, 'tz') else pd.Timestamp(spot_df.index[-1])
            _now_ts  = pd.Timestamp.now(tz="Asia/Kolkata") if hasattr(_last_ts, 'tz') and _last_ts.tz else pd.Timestamp.now()
            try:
                _staleness_min = (_now_ts - _last_ts).total_seconds() / 60
            except Exception:
                _staleness_min = 0
            if _staleness_min > 30:
                st.warning(
                    f"⚠️ **Data is {_staleness_min:.0f} minutes old** (latest candle: {_last_ts})  \n"
                    f"**The strategies cannot detect moves that happened after this time.**  \n"
                    f"This usually means recent historical-data fetches have been failing "
                    f"(check the API Log below for repeated timeouts/connection errors).  \n"
                    f"→ Click **🔄 Sync Feed** to fetch today's data.",
                    icon="🕐"
                )

        if spot_df.empty:
            st.error(f"⚠️ No data for `{user_input}` [{selected_timeframe}]. Click **Sync Feed** in the sidebar.")
        else:
            # ── Strategy engine ────────────────────────────────────────────────
            # Timed + fenced so a single strategy exception can't silently
            # collapse to "No Signal" — the Strategy Engine tab surfaces
            # both the runtime and any total-engine failure explicitly.
            _se_t0 = time.time()
            _se_engine_error = ""
            try:
                if "V2" in strategy_mode:
                    master_result = strategies.master_algo_brain_v2(spot_df)
                else:
                    master_result = strategies.master_algo_brain(spot_df)
            except Exception as _se_exc:
                _se_engine_error = f"{type(_se_exc).__name__}: {_se_exc}"
                _log_exc("StrategyEngine.master_algo_brain", _se_exc, f"symbol={user_input}")
                master_result = {"signal": "ENGINE ERROR", "action": "WAIT",
                                  "spot": float(spot_df["close"].iloc[-1]), "matrix": {}}
            _se_runtime_ms = (time.time() - _se_t0) * 1000
            if _block_new_alerts and _strategy_status in {"STALE", "FETCH_FAILED", "CACHE_PUBLICATION_FAILED", "NO_DATA"}:
                _blocked_matrix = {}
                for _name, _data in (master_result.get("matrix", {}) or {}).items():
                    _row = dict(_data or {})
                    _row["computed_action"] = _row.get("action", "WAIT")
                    _row["action"] = "WAIT"
                    _row["status"] = "BLOCKED_STALE_DATA"
                    _row["blocked_reason"] = f"latest_candle={_last_ts}"
                    _row["data_age_min"] = round(_staleness_min, 1)
                    _blocked_matrix[_name] = _row
                master_result["matrix"] = _blocked_matrix
                master_result["action"] = "WAIT"
                master_result["signal"] = f"BLOCKED_STALE_DATA | latest candle {_last_ts}"
            _cache_diag = api_helper.get_candle_pipeline_diagnostics(user_input, selected_timeframe)
            _cache_generation = int(_cache_diag.get("generation", _strategy_generation) or 0)
            _cache_tick_generation = int(_cache_diag.get("tick_generation", _tick_generation) or 0)
            _cycle_log_key = f"_strategy_cycle_log_{user_input}_{selected_timeframe}"
            _cycle_log_state = st.session_state.get(_cycle_log_key, {})
            _cycle_log_now = time.time()
            _should_log_cycle = (
                _cycle_log_state.get("strategy_generation") != _strategy_generation
                or _cycle_log_state.get("cache_generation") != _cache_generation
                or _cycle_log_state.get("input_status") != _strategy_status
                or _cycle_log_state.get("recovery_status") != _recovery_status
                or (_cycle_log_now - float(_cycle_log_state.get("ts", 0) or 0)) > 60
            )
            if _should_log_cycle:
                st.session_state[_cycle_log_key] = {
                    "ts": _cycle_log_now,
                    "strategy_generation": _strategy_generation,
                    "cache_generation": _cache_generation,
                    "tick_generation": _cache_tick_generation,
                    "input_status": _strategy_status,
                    "recovery_status": _recovery_status,
                }
                _strategy_cycle_key = (
                    f"{user_input}|{selected_timeframe}|{_strategy_generation}|"
                    f"{_cache_generation}|{_cache_tick_generation}|{_strategy_status}|{_recovery_status}"
                )
                _strategy_cycle_last_key = st.session_state.get("_strategy_cycle_log_key", "")
                _strategy_cycle_last_ts = float(st.session_state.get("_strategy_cycle_log_ts", 0.0) or 0.0)
                _strategy_cycle_now = time.time()
                if _strategy_cycle_key != _strategy_cycle_last_key or (_strategy_cycle_now - _strategy_cycle_last_ts) > 60.0:
                    st.session_state["_strategy_cycle_log_key"] = _strategy_cycle_key
                    st.session_state["_strategy_cycle_log_ts"] = _strategy_cycle_now
                    _log(
                        f"[StrategyCycle] symbol={user_input} tf={selected_timeframe} "
                        f"cycle={st.session_state.get('_se_cycle_count', 0) + 1} "
                        f"strategy_generation={_strategy_generation} cache_generation={_cache_generation} "
                        f"tick_generation={_cache_tick_generation} "
                        f"input_age_sec={spot_snapshot.get('age_sec')} "
                        f"status={_strategy_status} recovery={_recovery_status}"
                    )

            # v96b: Lightweight scanner diagnostics — one throttled line per
            # scan cycle confirming the pipeline is actually executing and
            # what data it's seeing. Cheap (no extra computation, reuses
            # values already computed above) and answers exactly the
            # question "is the scanner running, and on what data?" without
            # needing a separate diagnostics panel. Throttled to once per
            # 30s per symbol so it doesn't spam the log on every rerun.
            try:
                import time as _diag_t
                _diag_key = f"_scan_diag_ts_{user_input}"
                _diag_now = _diag_t.time()
                if (_diag_now - st.session_state.get(_diag_key, 0)) > 30:
                    st.session_state[_diag_key] = _diag_now
                    _last_candle_age = (
                        (datetime.now() - spot_df.index[-1].to_pydatetime()).total_seconds() / 60
                        if not spot_df.empty else -1
                    )
                    _mx = master_result.get("matrix", {})
                    _bc = sum(1 for v in _mx.values() if v.get("action") == "BUY")
                    _sc = sum(1 for v in _mx.values() if v.get("action") == "SELL")
                    _feature_log(
                        "scanner",
                        "heartbeat",
                        f"symbol={user_input} tf={selected_timeframe} candles={len(spot_df)} "
                        f"buy={_bc} sell={_sc} action={master_result.get('action','?')} "
                        f"last_candle_age={_last_candle_age:.1f}m",
                    )
                    _log(f"[ScannerDiag] {user_input} candles={len(spot_df)} "
                         f"last_candle_age={_last_candle_age:.1f}m strategies={len(_mx)} "
                         f"buy={_bc} sell={_sc} action={master_result.get('action','?')}")
            except Exception:
                pass

            matrix   = master_result.get("matrix", {})

            action   = master_result.get("action", "WAIT")

            # ── Use cache-first spot path — same source family as ticker bar ──
            # Current path: MarketCache/WS first, then cache-first resolver
            # (WS/MC → REST). This keeps strategy spot aligned with the live ticker.
            _mc_spot = _MC.get("spot_price", 0) if _MC else 0
            _mc_spot_src = _MC.get("spot_source", "STALE") if _MC else "STALE"
            _mc_spot_age = _MC.get("spot_age_secs", 999) if _MC else 999

            if _mc_spot > 0 and _mc_spot_age < 10:
                # Market cache has fresh WebSocket price (< 10s old) — use it
                spot_val = float(_mc_spot)
                spot_src = _mc_spot_src   # "WS" or "REST"
            else:
                # Cache stale or empty → cache-first resolver (WS/MC → REST)
                live_spot, live_src = _get_live_price_cache_first(
                    user_input, max_ws_age=15.0, allow_rest=True)
                if live_spot and live_spot > 0:
                    spot_val = float(live_spot)
                    spot_src = live_src
                    # Also push fresh REST price back into cache
                    if _MC:
                        try:
                            _MC._data["spot_price"]  = spot_val
                            _MC._data["spot_source"] = spot_src
                        except Exception:
                            pass
                else:
                    spot_val = float(master_result.get("spot", spot_df["close"].iloc[-1]))
                    spot_src = "DB"

            # Store in session_state so ATM fragment can use same spot
            st.session_state["_atm_spot_val"] = spot_val

            # Strategy matrix cards
            if matrix:
                strats = list(matrix.keys())
                n_cols = min(len(strats), 5)
                rows   = [strats[i:i+n_cols] for i in range(0, len(strats), n_cols)]
                for row in rows:
                    cols_st = st.columns(len(row))
                    for col, sname in zip(cols_st, row):
                        d   = matrix[sname]
                        css = ("strat-buy" if d["action"]=="BUY" else
                               "strat-sell" if d["action"]=="SELL" else "strat-scan")
                        ico = "🟢" if d["action"]=="BUY" else ("🔴" if d["action"]=="SELL" else "🔄")
                        with col:
                            st.markdown(
                                f'<div class="strat-card {css}">{ico} {sname}<br>'
                                f'<span style="font-size:0.65rem;opacity:0.75;">{d["signal"][:28]}</span></div>',
                                unsafe_allow_html=True,
                            )

            # ── Consensus banner + tiered alerts ───────────────────────────
            # Store signal state in session_state for _signal_banner_fragment().
            # The fragment rerenders every 2s with LIVE spot from market_cache,
            # eliminating the "WATCH BUY spot frozen at ₹23,947 while ticker
            # shows ₹23,971" problem caused by stale main-page spot_val.
            from market_intelligence import resolve_live_alert_candidate
            _buy_count  = sum(1 for v in master_result.get("matrix",{}).values() if v.get("action")=="BUY")
            _sell_count = sum(1 for v in master_result.get("matrix",{}).values() if v.get("action")=="SELL")
            _candidate_state = resolve_live_alert_candidate(master_result.get("matrix", {}), alert_threshold)
            _candidate_direction = _candidate_state.get("candidate_direction")
            _display_action = "BUY" if _candidate_direction == "CE" else "SELL" if _candidate_direction == "PE" else action
            _fast_act    = master_result.get("fast_signal")
            _fast_source = master_result.get("fast_source","")

            st.session_state["_se_cycle_count"] = st.session_state.get("_se_cycle_count", 0) + 1
            st.session_state["_live_strategy_signal"] = {
                "action":          _display_action,
                "buy_count":       _buy_count,
                "sell_count":      _sell_count,
                "alert_threshold": alert_threshold,
                "watch_threshold": watch_threshold,
                "signal_text":     master_result.get("signal",""),
                "candidate_direction": _candidate_direction,
                "candidate_reason": _candidate_state.get("reason", ""),
                "agreeing_strategies": _candidate_state.get("buy_strategies" if _candidate_direction == "CE" else "sell_strategies", []),
                "opposing_strategies": _candidate_state.get("sell_strategies" if _candidate_direction == "CE" else "buy_strategies", []),
                "agreeing_families": _candidate_state.get("agreeing_families", []),
                "fast_act":        _fast_act,
                "fast_source":     _fast_source,
                "n_strats":        len(master_result.get("matrix",{})),
                # ── Strategy Engine tab diagnostics (observational only — no
                # strategy logic/threshold is read from or written by this) ──
                "matrix":          matrix,
                "strategy_mode":   strategy_mode,
                "symbol":          user_input,
                "timeframe":       selected_timeframe,
                "candles":         len(spot_df),
                "data_age_min":    _staleness_min,
                "input_status":    _strategy_status,
                "recovery_status": _recovery_status,
                "strategy_generation": _strategy_generation,
                "cache_generation": _cache_generation,
                "tick_generation": _cache_tick_generation,
                "latest_candle_ts": _last_ts,
                "runtime_ms":      _se_runtime_ms,
                "engine_error":    _se_engine_error,
                "cycle_count":     st.session_state["_se_cycle_count"],
                "last_cycle_ts":   time.time(),
            }

            # Fragment renders the banner with live spot (2s refresh, no page rerun)
            _signal_banner_fragment()

            # Log-to-alert-log and DNA snapshot happen in main flow (side effects)
            _index_signal_text = master_result.get("signal", "Index signal")
            st.session_state["_index_alert_candidate"] = {
                **_candidate_state,
                "signal_text": _index_signal_text,
                "symbol": user_input,
                "timeframe": selected_timeframe,
                "generated_at": time.time(),
            }
            st.session_state["_idx_buy_flag"] = (_candidate_direction == "CE")
            st.session_state["_idx_sell_flag"] = (_candidate_direction == "PE")
            st.session_state["_idx_signal_text"] = _index_signal_text

            if _candidate_direction == "CE":
                log_new_alert(user_input, "MULTI-STRAT BUY",
                              master_result.get("signal","BUY consensus"),
                              "Multi-Strategy consensus", entry=spot_val, min_acc=min_accuracy_filter)
                try:
                    from market_intelligence import capture_market_snapshot
                    st.session_state.setdefault("_tmis_snapshots", {})[user_input] = \
                        capture_market_snapshot(spot_df, live_price=spot_val, label="BUY entry")
                except Exception:
                    pass
            elif _candidate_direction == "PE":
                log_new_alert(user_input, "MULTI-STRAT SELL",
                              master_result.get("signal","SELL consensus"),
                              "Multi-Strategy consensus", entry=spot_val, min_acc=min_accuracy_filter)
                try:
                    from market_intelligence import capture_market_snapshot
                    st.session_state.setdefault("_tmis_snapshots", {})[user_input] = \
                        capture_market_snapshot(spot_df, live_price=spot_val, label="SELL entry")
                except Exception:
                    pass
            elif _fast_act == "BUY":
                log_new_alert(user_input, _fast_source, master_result.get("signal",""),
                              "Vol/Momentum Explosion — 75%+ Win", entry=spot_val, min_acc=0)
            elif _fast_act == "SELL":
                log_new_alert(user_input, _fast_source, master_result.get("signal",""),
                              "Vol/Momentum Explosion — 75%+ Win", entry=spot_val, min_acc=0)
            elif _buy_count >= watch_threshold and _buy_count < alert_threshold:
                # WATCH level only — log for monitoring, no F&O trade registered
                log_new_alert(user_input, f"WATCH-BUY ({_buy_count} signals)",
                              master_result.get("signal","Watch signal"),
                              f"Monitoring only {_buy_count}/{alert_threshold} — no F&O alert",
                              entry=spot_val, min_acc=0)
            elif _sell_count >= watch_threshold and _sell_count < alert_threshold:
                # WATCH level only — log for monitoring, no F&O trade registered
                log_new_alert(user_input, f"WATCH-SELL ({_sell_count} signals)",
                              master_result.get("signal","Watch signal"),
                              f"Monitoring only {_sell_count}/{alert_threshold} — no F&O alert",
                              entry=spot_val, min_acc=0)

            # ── Trend Energy Engine (Sideways Market Killer) ──────────────────
            try:
                from market_intelligence import calculate_trend_energy, calculate_momentum_decay
                _te = calculate_trend_energy(spot_df)
                _md = calculate_momentum_decay(spot_df)
                te_energy = _te.get("energy", 50)
                te_label  = _te.get("label", "—")
                te_block  = _te.get("block_entry", False)
                md_decay  = _md.get("decay_score", 0)
                md_label  = _md.get("label", "Healthy")
                md_exit   = _md.get("exit_signal", False)

                # Color codes
                te_col = "#34d399" if te_energy>=60 else "#f59e0b" if te_energy>=40 else "#f87171"
                md_col = "#34d399" if md_decay<35    else "#f59e0b" if md_decay<55   else "#f87171"

                with st.expander(
                    f"⚡ Trend Energy: {te_energy}/100 ({te_label})  |  💀 Decay: {md_decay}/100 ({md_label})",
                    expanded=(te_block or md_exit)
                ):
                    tc1, tc2, tc3, tc4 = st.columns(4)
                    tc1.metric("Trend Energy", f"{te_energy}/100",
                               delta="Block" if te_block else "Trade OK")
                    tc2.metric("ADX",   f"{_te.get('adx',0):.0f}",
                               delta="Rising" if _te['components'].get('ADX',{}).get('rising') else "Flat")
                    tc3.metric("Momentum Decay", f"{md_decay}/100")
                    tc4.metric("Vol Ratio", f"{_te.get('vol_ratio',0):.1f}×")

                    if te_block:
                        st.error(f"🚫 **SIDEWAYS MARKET DETECTED** — Trend Energy {te_energy}/100. CE/PE entries BLOCKED automatically in backtester.")
                    if md_exit:
                        st.warning(f"⚠ **Momentum Decay EXIT signal** — Decay {md_decay}/100 ({md_label}): {_md.get('summary','')}")

                    # Trend energy component bars
                    te_comps = _te.get("components", {})
                    if te_comps:
                        cc = st.columns(4)
                        for ci, (cname, cdata) in enumerate(te_comps.items()):
                            cc[ci].metric(cname, f"{cdata['points']}/25",
                                          f"{cdata['value']}{cdata.get('unit','')}")
            except Exception:
                pass

            # ── Market Structure Engine panel ─────────────────────────────────
            ms_phase   = master_result.get("ms_phase",   "Choppy")
            ms_score   = master_result.get("ms_score",   50)
            ms_summary = master_result.get("ms_summary", "")
            ms_breakout = master_result.get("ms_breakout", {})

            if ms_phase or ms_score:
                _phase_color = {
                    "Markup": "🟢", "Accumulation": "🟡",
                    "Markdown": "🔴", "Distribution": "🟠", "Choppy": "⚪"
                }
                _icon = _phase_color.get(ms_phase, "⚪")

                with st.expander(
                    f"{_icon} **Market Structure: {ms_phase}** — Score {ms_score}/100",
                    expanded=(ms_phase in ("Markup", "Markdown") or ms_breakout.get("alert"))
                ):
                    sc1, sc2, sc3 = st.columns(3)
                    sc1.metric("Phase",       ms_phase)
                    sc2.metric("Structure Score", f"{ms_score}/100")
                    mkt_result_ms = master_result.get("matrix", {}).get("Mkt_Structure", {})
                    sc3.metric("Swing Labels", f"SH:{mkt_result_ms.get('phase','?')} | Phase:{ms_phase}")

                    if ms_summary:
                        st.caption(ms_summary)

                    if ms_breakout.get("alert"):
                        btype = ms_breakout.get("type", "")
                        if btype == "breakout":
                            st.warning(f"⚡ Breakout Watch: {ms_breakout.get('message','')}")
                        else:
                            st.warning(f"⚡ Breakdown Watch: {ms_breakout.get('message','')}")

                    # Last swing pivots table
                    ms_matrix = master_result.get("matrix", {}).get("Mkt_Structure", {})
                    st.caption(f"Signal: {ms_matrix.get('signal','—')}")

            # ── ATM Options Radar — moved back to original position (v78) ─────
            # Per explicit request: rendered directly above the Premium Box,
            # restoring pre-v75 visual layout. TRADE-OFF (please read):
            # this position sits inside ~15 conditional blocks (Trend Energy /
            # Market Structure expanders, auto_pilot_active gate, ce_target/
            # pe_target validity gate) whose presence varies with market state.
            # That variability is what caused the v75 "stuck ATM strike" bug —
            # an orphaned duplicate fragment frozen on an old strike, sitting
            # alongside the live one, that Sync Feed/Load Live Prices couldn't
            # clear. In steady state (market open, auto-pilot on, ATM stable)
            # this position is usually fine; risk reappears specifically around
            # state transitions (ATM strike shift, alert-window close at 15:15,
            # auto-pilot toggled). If the duplicate-block symptom returns, the
            # fix is to move this call back to the stable position above
            # _portfolio_mtm_fragment() (see git history / previous version).

            # Main-flow ATM: compute signals and store for fragment to display
            # Runs less frequently (only when auto-pilot triggers a rerun)
            _atm_in_hours = api_helper.is_market_hours()
            # v79 FIX: reuse the ATM Options Radar fragment's calculation
            # (run_every=2, clean timer) instead of redundantly recomputing
            # it here on the MAIN FLOW's irregular full-page-rerun cadence.
            # This was the source of duplicate [ATM] log lines at near-identical
            # timestamps with uneven 3-6s gaps between them — two independent
            # call sites computing the same thing, one on a clean timer, one
            # whenever Streamlit happened to do a full rerun for any reason.
            import time as _atm_main_t
            _atm_cache_age = _atm_main_t.time() - st.session_state.get("_atm_radar_ts", 0)
            _cached_ce = st.session_state.get("_atm_radar_ce", "")
            _cached_pe = st.session_state.get("_atm_radar_pe", "")
            if _atm_in_hours and _cached_ce and _cached_pe and _atm_cache_age < 3:
                ce_target, pe_target = _cached_ce, _cached_pe
            else:
                # Cold start / cache stale / market just opened — compute directly
                ce_target, pe_target = api_helper.get_atm_options(user_input, spot_val) if _atm_in_hours else ("","")

            if ce_target and pe_target:
                opt_days = 10 if selected_timeframe in ("1m","3m","5m") else 20

                # ── Smart candle-close fetch — no arbitrary time buffers ─────────
                # KEY INSIGHT: on a 5-minute timeframe, new OHLCV data only
                # appears every 5 minutes when a candle CLOSES. Fetching historical
                # data between candle closes is redundant (same data) AND causes
                # circuit breaker (30+ API calls/min vs AngelOne's ~3/s limit).
                #
                # Fix: fetch ONLY when the latest candle in the DB is older than
                # the candle interval. Between closes, the DB is current — no call needed.
                #
                # ── Async candle prefetch — no longer blocks render thread ────
                # Old: ensure_cache_loaded called inline = 2 chunks × 2 symbols
                #      = up to 6 blocking API calls (with retries: 18+ seconds!)
                # New: fire background threads via MarketCache.prefetch_candles_async
                #      → render continues immediately; data available next cycle.
                # Smart fallback: if data IS already in DB (same ATM as last scan),
                # ensure_cache_loaded is a fast DB read — still safe to call inline.
                _atm_shifted = (st.session_state.get("_last_atm_key", "") !=
                                f"{ce_target}:{pe_target}")
                if _atm_shifted and _MC and api_helper.is_market_hours():
                    # ATM shifted to a new contract — prefetch candles AND subscribe to WS
                    # Guard: only prefetch during market hours (not at midnight)
                    _MC.prefetch_candles_async(
                        [ce_target, pe_target],
                        timeframe=selected_timeframe,
                        days=opt_days
                    )
                    # Auto-subscribe new CE/PE to WebSocket so market_cache gets ticks
                    try:
                        from api_helper import LIVE_FEED, start_websocket_for_symbols
                        if LIVE_FEED.is_running():
                            LIVE_FEED._subscribe_more([ce_target, pe_target])
                        elif not LIVE_FEED.is_running():
                            # WS not running — start it with new contracts
                            start_websocket_for_symbols([ce_target, pe_target,
                                                         "NIFTY 50", "BANK NIFTY"])
                    except Exception:
                        pass
                    st.session_state["_last_atm_key"] = f"{ce_target}:{pe_target}"
                else:
                    # Same ATM as last scan — DB already has data, fast read OK
                    api_helper.ensure_cache_loaded(ce_target, selected_timeframe, days=opt_days)
                    api_helper.ensure_cache_loaded(pe_target, selected_timeframe, days=opt_days)

                # ── Re-subscribe WebSocket when ATM strike shifts ─────────────
                # Root cause of entry price stuck at old value: when NIFTY moves
                # and ATM shifts from 23200→23250, the WebSocket is still subscribed
                # to old tokens. The candle cache tick update never fires for the
                # new CE/PE, so ce_ltp comes from stale DB data at the old price.
                _atm_key = "_last_ws_atm"
                _last_ws_atm = st.session_state.get(_atm_key, "")
                if f"{ce_target}:{pe_target}" != _last_ws_atm:
                    # ATM shifted — subscribe new tokens to WebSocket
                    try:
                        _ws_mgr = api_helper.get_live_feed_manager()
                        if _ws_mgr and hasattr(_ws_mgr, "_subscribe_more"):
                            _ws_mgr._subscribe_more([ce_target, pe_target])
                    except Exception:
                        pass
                    st.session_state[_atm_key] = f"{ce_target}:{pe_target}"

                ce_df = api_helper.get_data_from_db(ce_target, timeframe_key=selected_timeframe)
                pe_df = api_helper.get_data_from_db(pe_target, timeframe_key=selected_timeframe)

                # ── Live prices from market_cache — NO REST calls ─────────────
                # Since the main page now rerenders only on Guardian events, REST
                # calls here would always be stale (last rerender = minutes ago).
                # market_cache has WebSocket/REST prices that are ≤ 2s old always.
                # Signal computation uses these; display is handled by the fragment.
                _mc_ce = _MC.get("ce_ltp", 0) if _MC else 0
                _mc_pe = _MC.get("pe_ltp", 0) if _MC else 0
                _mc_ce_src = _MC.get("ce_src", "—") if _MC else "—"
                _mc_pe_src = _MC.get("pe_src", "—") if _MC else "—"

                # If cache has valid prices use them, else try single REST call
                if _mc_ce > 0:
                    ce_ltp, ce_src = _mc_ce, _mc_ce_src
                else:
                    try:
                        ce_ltp, ce_src = _get_live_price_cache_first(
                            ce_target, max_ws_age=20.0, allow_rest=True)
                    except Exception:
                        ce_ltp, ce_src = None, "FAIL"

                if _mc_pe > 0:
                    pe_ltp, pe_src = _mc_pe, _mc_pe_src
                else:
                    try:
                        pe_ltp, pe_src = _get_live_price_cache_first(
                            pe_target, max_ws_age=20.0, allow_rest=True)
                    except Exception:
                        pe_ltp, pe_src = None, "FAIL"

                # DB stale fallback (last resort only)
                _ce_db_age = 999
                if not ce_ltp and ce_df is not None and not ce_df.empty:
                    try:
                        _last_idx = ce_df.index[-1]
                        _now_utc  = pd.Timestamp.now(tz="UTC") if _last_idx.tzinfo else pd.Timestamp.now()
                        _ce_db_age = (_now_utc - _last_idx).total_seconds() / 60
                    except Exception:
                        _ce_db_age = 999
                    ce_ltp = _safe_float(ce_df["close"].iloc[-1])
                    ce_src = f"DB(stale {_ce_db_age:.0f}m)"

                _pe_db_age = 999
                if not pe_ltp and pe_df is not None and not pe_df.empty:
                    try:
                        _last_idx = pe_df.index[-1]
                        _now_utc  = pd.Timestamp.now(tz="UTC") if _last_idx.tzinfo else pd.Timestamp.now()
                        _pe_db_age = (_now_utc - _last_idx).total_seconds() / 60
                    except Exception:
                        _pe_db_age = 999
                    pe_ltp = _safe_float(pe_df["close"].iloc[-1])
                    pe_src = f"DB(stale {_pe_db_age:.0f}m)"

                # Store in session_state for ATM fragment to display with live timestamp
                st.session_state["_atm_spot_val"]    = spot_val   # needed for auto-registration
                st.session_state["_atm_ce_contract"] = ce_target
                st.session_state["_atm_pe_contract"] = pe_target
                st.session_state["_atm_ce_ltp"]      = ce_ltp or 0
                st.session_state["_atm_pe_ltp"]      = pe_ltp or 0
                st.session_state["_atm_ce_src"]      = ce_src
                st.session_state["_atm_pe_src"]      = pe_src
                # ── Tell market_cache the new ATM contracts ───────────────
                # Without this, ce_ltp/pe_ltp in the cache stay keyed to the
                # OLD contract (e.g. 23400CE) after ATM shifts to 23350CE.
                # The fragment then reads stale prices stuck at shift time.
                if _MC:
                    try:
                        _MC.set_atm_contracts(ce_target, pe_target)
                    except Exception:
                        pass

                # ── Pre-warm ATM ±1 and ±2 strikes ───────────────────────
                # Subscribe the 4 surrounding strikes to WebSocket so when
                # NIFTY drifts one or two strikes, prices are already in
                # LIVE_FEED without any delay.
                # WebSocket handles 200+ simultaneous subscriptions — this
                # adds 8 symbols (4 CE + 4 PE). No REST calls, no rate limit.
                if _MC and api_helper.is_market_hours() and ce_target:
                    try:
                        import re as _atm_re
                        _ce_m = _atm_re.match(
                            r"NIFTY(\d{2}[A-Z]{3}\d{2})(\d+)CE", ce_target)
                        if _ce_m:
                            _exp_str = _ce_m.group(1)       # "16JUN26"
                            _atm_str = int(_ce_m.group(2))  # 23850
                            _stp = 50  # NIFTY strike step
                            _warm = []
                            for _off in (-2, -1, 1, 2):     # skip 0 = already ATM
                                _s = _atm_str + _off * _stp
                                _warm.append(f"NIFTY{_exp_str}{_s}CE")
                                _warm.append(f"NIFTY{_exp_str}{_s}PE")
                            _open_c = list(st.session_state.get("open_live_alerts",{}).keys())
                            _MC.set_watch_contracts(list(set(_open_c + _warm)))
                    except Exception:
                        pass

                # ── Session expiry detection + staleness warning ──────────
                # Accept WS (WebSocket), REST, and LIVE as valid live price sources.
                # Previously only "LIVE" (old REST label) was accepted.
                # After the market_cache fix, sources are "WS" or "REST" — never "LIVE".
                _live_srcs    = ("WS", "REST", "LIVE")
                _prices_live  = ce_src in _live_srcs or pe_src in _live_srcs
                if not _prices_live:
                    # Both prices are DB fallback — session likely expired
                    st.error(
                        "⚠️ **LIVE PRICES UNAVAILABLE — SESSION MAY HAVE EXPIRED.**  "
                        "All prices are from the last saved candle (may be stale).  "
                        "SL/Target checks and Guardian health scores are unreliable.  "
                        "**Go to Settings → Reconnect AngelOne** to restore live prices."
                    )
                    # Auto-attempt silent relogin using stored credentials
                    _relogin_key = "last_relogin_attempt"
                    _now_ts = datetime.now()
                    _last_try = st.session_state.get(_relogin_key)
                    if not _last_try or (_now_ts - _last_try).total_seconds() > 120:
                        st.session_state[_relogin_key] = _now_ts
                        try:
                            if api_helper.login():
                                st.toast("✅ Session renewed automatically", icon="🔑")
                        except Exception:
                            pass
                elif ce_src == "DB" or pe_src == "DB":
                    # One price is live but the other is from DB
                    _stale_sym = ce_target if ce_src == "DB" else pe_target
                    st.warning(
                        f"⚠️ `{_stale_sym}` price is from last saved candle — "
                        f"live fetch failed. Check token validity."
                    )

                live_ce_alert = None
                live_pe_alert = None
                # Initialize in session_state so Premium Box fragment can read them
                # immediately (before they are computed below)
                if "live_ce_alert_ts" not in st.session_state:
                    st.session_state["_live_ce_alert"] = None
                    st.session_state["_live_pe_alert"] = None
                open_alert_updates = {}

                def _best_option_signal(df_opt, ltp_val, contract, side):
                    """Run 3 strategies on options data, return the strongest signal."""
                    # v79 FIX (root cause, not just symptom): this is the real
                    # explanation for entries like ₹99.45 persisting for DAYS
                    # (seen identically on 19-Jun AND repeatedly on 23-Jun in
                    # the Alert Log) — far beyond what a single stale 5-min
                    # candle could cause. The weekly contract symbol stays the
                    # SAME across multiple days until expiry, so the candle
                    # cache for a contract accumulates multi-day history under
                    # one key. When NIFTY's ATM strike revisits a contract that
                    # had fallen out of the actively-tracked ATM±N window (very
                    # common on expiry day — today's spot whipsawed between
                    # 23800-23950 repeatedly), the dataframe handed to these
                    # strategies could have its last row be a candle from a
                    # PREVIOUS day, never refreshed because nothing had been
                    # actively pulling fresh candles for that contract in the
                    # meantime. df.tail(lookback)["close"].iloc[-1] then
                    # silently returns that old close as if it were current.
                    # Guard: skip strategy evaluation entirely if the last
                    # candle is stale, rather than computing a signal from it.
                    #
                    # v95 FIX: Distinguish two fundamentally different staleness cases:
                    #
                    # A) CROSS-SESSION staleness — last candle is from a PREVIOUS trading
                    #    day (e.g. Friday's close, seen again Monday/Tuesday after the
                    #    contract re-enters the ATM+N window).  Raw wall-clock age is huge
                    #    (5515 min = 91h) but it just means "no today's data yet".
                    #    Action: trigger a background prefetch; skip ONE scan cycle.
                    #
                    # B) INTRA-SESSION staleness — last candle is from TODAY but > 20 min
                    #    ago (contract fell out of ATM window mid-day).  Genuine data-gap
                    #    risk — strategies would compute signals on a candle that missed a
                    #    large intra-day move.
                    #    Action: skip this scan cycle (same as before v95).
                    try:
                        if df_opt is not None and not df_opt.empty:
                            _last_candle_ts = df_opt.index[-1] if df_opt.index.name or hasattr(df_opt.index, "to_pydatetime") else None
                            if _last_candle_ts is None and "timestamp" in df_opt.columns:
                                _last_candle_ts = df_opt["timestamp"].iloc[-1]
                            if _last_candle_ts is not None:
                                import pandas as _pd_chk
                                _ts_parsed = _pd_chk.Timestamp(_last_candle_ts)
                                if _ts_parsed.tzinfo is not None:
                                    _ts_parsed = _ts_parsed.tz_localize(None)
                                _age_min = (datetime.now() - _ts_parsed.to_pydatetime()).total_seconds() / 60
                                if _age_min > 20:
                                    # Classify: cross-session (prev day) vs intra-session (today gap)
                                    _today_date  = datetime.now().date()
                                    _candle_date = _ts_parsed.to_pydatetime().date()
                                    _is_cross_session = (_candle_date < _today_date)

                                    # v96d: stale option candles here mean "skip this
                                    # option-strategy scan cycle", not "a user-facing
                                    # alert was rejected". Index-driven fallback can
                                    # still proceed on live price, so do not pollute
                                    # Alert Rejection Monitor with these scanner-level
                                    # skips.
                                    _feature_log(
                                        "scanner",
                                        "candle_stale",
                                        (f"cross_session={_candle_date}"
                                         if _is_cross_session
                                         else f"intraday_gap={_age_min:.0f}m"),
                                        contract=contract,
                                        strategy=side,
                                    )

                                    _stale_dedup_key = f"_stale_log_{contract}"
                                    _stale_last = st.session_state.get(_stale_dedup_key, 0)
                                    import time as _stale_t
                                    _now_t = _stale_t.time()

                                    if _is_cross_session:
                                        # Case A: previous-day data — trigger prefetch, log once per 10 min
                                        if (_now_t - _stale_last) > 600:
                                            st.session_state[_stale_dedup_key] = _now_t
                                            _log(f"[Registration] CROSS-SESSION candle for {contract} — "
                                                 f"last candle {_candle_date} ({_age_min:.0f}min ago). "
                                                 f"Triggering background refresh; will retry next cycle.")
                                        if _MC:
                                            try:
                                                _MC.prefetch_candles_async(
                                                    [contract],
                                                    timeframe=selected_timeframe,
                                                    days=10
                                                )
                                            except Exception:
                                                pass
                                    else:
                                        # Case B: intra-session gap — log once per 5 min
                                        if (_now_t - _stale_last) > 300:
                                            st.session_state[_stale_dedup_key] = _now_t
                                            _log(f"[Registration] SKIPPED strategy scan on {contract} — "
                                                 f"candle data is {_age_min:.0f}min stale (intra-session gap: "
                                                 f"contract re-entered ATM window after falling out mid-day). "
                                                 f"Refusing to trade on stale candles.")
                                    return None, {}
                    except Exception:
                        pass   # if staleness can't be determined, fall through (backward compat)

                    sigs = {}
                    try:
                        sigs["FO_Sniper"]      = strategies.apply_pro_options_sniper(df_opt)
                        sigs["Vol_Explosion"]  = strategies.apply_volume_explosion(df_opt)
                        sigs["Momentum_Burst"] = strategies.apply_momentum_burst(df_opt, lookback=5)
                    except Exception:
                        pass
                    # Priority: Vol_Explosion → FO_Sniper → Momentum_Burst
                    for sname in ["Vol_Explosion", "FO_Sniper", "Momentum_Burst"]:
                        s = sigs.get(sname, {})
                        if s.get("action") in ("BUY", "SELL"):
                            # v79 FIX: these strategies compute "entry" from the
                            # candle dataframe's last CLOSE price (df.tail(n)
                            # ["close"].iloc[-1]), which only changes once per
                            # candle (5 minutes here). ltp_val (the live tick)
                            # was already being passed into this function but
                            # never actually used — every signal fired within
                            # the same 5-min candle reused the identical stale
                            # entry price. That's why repeated Momentum_Burst/

                            # Vol_Explosion registrations on the same contract
                            # showed the exact same Entry (e.g. ₹99.45) over and
                            # over even though each was logged as a fresh trade.
                            # Override with the live price actually available
                            # at the moment this signal is being registered.
                            if ltp_val and ltp_val > 0:
                                _orig_entry = _safe_float(s.get("entry", ltp_val))
                                s = dict(s)
                                s["entry"] = ltp_val
                                # v79 FIX (part 2): SL/Target were left computed
                                # from the OLD stale entry (e.g. SL = stale_entry
                                # - atr*1.5). Once entry jumps to the live price,
                                # those absolute SL/TGT numbers no longer relate
                                # to it at all — this is exactly why the logs
                                # were full of "[Registration] SL >= entry —
                                # auto-corrected" spam: the gate was catching
                                # this exact mismatch every time and silently
                                # papering over it with a generic 50%-of-entry
                                # stop, discarding the strategy's intended risk
                                # distance. Rebase SL/Target by preserving the
                                # original RATIO of risk (entry-to-SL distance)
                                # and reward (entry-to-target distance) onto the
                                # live entry, instead of reusing stale absolute
                                # prices.
                                if _orig_entry > 0:
                                    _orig_sl  = _safe_float(s.get("sl", 0))
                                    _orig_tgt = _safe_float(s.get("target", 0))
                                    if _orig_sl > 0:
                                        _sl_ratio = _orig_sl / _orig_entry
                                        s["sl"] = round(ltp_val * _sl_ratio, 2)
                                    if _orig_tgt > 0:
                                        _tgt_ratio = _orig_tgt / _orig_entry
                                        s["target"] = round(ltp_val * _tgt_ratio, 2)
                            _log(f"[Registration] {sname} signal on {contract} ({side}): "
                                 f"{s.get('signal','')} | live entry=₹{ltp_val:.2f}")
                            return sname, s
                    return None, {}

                # ── Strike Selection Mode ─────────────────────────────────
                # Read ladder data and sidebar mode to potentially shift target strike
                _sm = st.session_state.get("_strike_mode", "ATM Only")
                _active_ce_target = ce_target
                _active_pe_target = pe_target
                if _sm != "ATM Only":
                    _ldr_data  = st.session_state.get("_premium_ladder", {})
                    _ldr_mig   = _ldr_data.get("migration", {})
                    _ldr_bonus = st.session_state.get("_ladder_bull_bonus", 0)
                    import re as _sm_re
                    _ce_m = _sm_re.match(r"NIFTY(\d{2}[A-Z]{3}\d{2})(\d+)CE", ce_target or "")
                    if _ce_m:
                        _exp_sm = _ce_m.group(1)
                        _atm_sm = int(_ce_m.group(2))
                        _step_sm = 50

                        if _sm == "ATM+1 Dynamic":
                            # Bullish expansion → prefer ATM+1 CE; bearish → ATM-1 PE
                            if _ldr_bonus >= 15:
                                _candidate_ce = f"NIFTY{_exp_sm}{_atm_sm + _step_sm}CE"
                                _log(f"[StrikeMode] ATM+1 Dynamic: bullish → {_candidate_ce}")
                                _active_ce_target = _candidate_ce
                            elif _ldr_bonus <= -15:
                                _candidate_pe = f"NIFTY{_exp_sm}{_atm_sm - _step_sm}PE"
                                _log(f"[StrikeMode] ATM+1 Dynamic: bearish → {_candidate_pe}")
                                _active_pe_target = _candidate_pe

                        elif _sm == "Ladder Optimized":
                            # Pick strike with fastest premium expansion vs ATM
                            _ce_ldr_d = _ldr_data.get("CE", {})
                            _atm_p    = _ce_ldr_d.get("ATM", (0,999))[0]
                            _p1       = _ce_ldr_d.get("ATM+1", (0,999))[0]
                            _p2       = _ce_ldr_d.get("ATM+2", (0,999))[0]
                            if _atm_p > 0 and _ldr_bonus > 0:
                                # Prefer ATM+1 if it has >= 50% of ATM premium (enough liquidity)
                                if _p1 > _atm_p * 0.45:
                                    _active_ce_target = f"NIFTY{_exp_sm}{_atm_sm + _step_sm}CE"
                                    _log(f"[StrikeMode] Ladder Optimized: {_active_ce_target}")

                # Apply selected target for this cycle
                if _active_ce_target != ce_target:
                    _log(f"[StrikeMode] CE shifted: {ce_target} → {_active_ce_target}")
                if _active_pe_target != pe_target:
                    _log(f"[StrikeMode] PE shifted: {pe_target} → {_active_pe_target}")

                # "auto_pilot_active" (no underscore) is the key set by the sidebar toggle
                # "_auto_pilot_active" (with underscore) was WRONG — always returned False,
                # which silently blocked every CE/PE registration attempt from the index signal.
                _auto_pilot_on = bool(st.session_state.get("auto_pilot_active", False))
                _index_candidate = dict(st.session_state.get("_index_alert_candidate") or {})
                _candidate_direction = str(_index_candidate.get("candidate_direction", "") or "")
                _index_says_buy = (_candidate_direction == "CE")
                _index_says_sell = (_candidate_direction == "PE")
                _index_signal_text = str(st.session_state.get("_idx_signal_text", ""))
                _selected_symbol = str(st.session_state.get("_selected_asset", "NIFTY 50") or "NIFTY 50")
                _selected_tf = str(st.session_state.get("_selected_tf", "5m") or "5m")

                try:
                    # ── CE registration: option-strategy first, index-driven fallback ────
                    # Synthetic CE runs even when ce_df is empty (uses live WebSocket LTP)
                    if ce_ltp and ce_ltp > 0:
                        ce_strat, ce_sig = (None, {})
                        if not ce_df.empty:
                            ce_strat, ce_sig = _best_option_signal(ce_df, ce_ltp, _active_ce_target, "CE")
                            if ce_strat and ce_sig.get("action") in ("BUY", "SELL"):
                                ce_sig = _decorate_signal_for_admission(
                                    ce_sig,
                                    contract=_active_ce_target or ce_target,
                                    option_type="CE",
                                    candidate_state=_index_candidate,
                                    signal_text=_index_signal_text,
                                    symbol=_selected_symbol,
                                    timeframe=_selected_tf,
                                )
                            open_alert_updates[ce_target] = (ce_df, ce_sig, ce_ltp)
                        if not (ce_strat and ce_sig.get("action") in ("BUY","SELL")):
                            if _index_says_buy and _auto_pilot_on:
                                import time as _t_idx
                                ce_strat = "Index_Signal"
                                ce_sig   = {"action":"BUY","signal":f"📊 {_index_signal_text}",
                                            "entry":ce_ltp,"sl":round(ce_ltp*0.50,2),
                                            "target":round(ce_ltp*1.25,2),"_generated_at":_t_idx.time()}
                                ce_sig = _decorate_signal_for_admission(
                                    ce_sig,
                                    contract=_active_ce_target or ce_target,
                                    option_type="CE",
                                    candidate_state=_index_candidate,
                                    signal_text=_index_signal_text,
                                    symbol=_selected_symbol,
                                    timeframe=_selected_tf,
                                )
                                _log(f"[IndexDriven] CE alert from index BUY: "
                                     f"entry=₹{ce_ltp} auto_pilot={_auto_pilot_on}")
                        if ce_strat and ce_sig.get("action") in ("BUY","SELL"):
                            ana = _build_option_analysis(ce_df, ce_sig, live_price=ce_ltp)
                            _ce_reg_data = {"Strategy": ce_strat,
                                             "Signal": ce_sig.get("signal",""),
                                             "Entry": ce_sig.get("entry", ce_ltp or 0),
                                             "Current Price": ce_ltp,
                                             "Stop Loss": ce_sig.get("sl", 0),
                                             "Target": ce_sig.get("target", 0),
                                             "analysis": ana,
                                             "price_source": ce_src,
                                             "registered": False}   # flag
                            _ce_stale = ce_src.startswith("DB(stale") and _ce_db_age > 10
                            if _ce_stale:
                                _log_signal_rejection(ce_target, ce_strat, ce_sig,
                                    f"Stale price guard: entry from DB cache {_ce_db_age:.0f}m old — "
                                    f"would register wrong entry ₹{ce_ltp:.2f}. Skipping.")
                            else:
                                try:
                                    # Use _active_ce_target (may differ from ce_target
                                    # when Strike Selection Mode shifts to ATM+1)
                                    _reg_ce_contract = _active_ce_target or ce_target
                                    # v79 FIX: only mark registered=True if the
                                    # call actually succeeded (see return-value
                                    # fix in _register_live_alert) — previously
                                    # this was set unconditionally, so a BLOCKED
                                    # attempt (cooldown, accuracy filter, etc.)
                                    # would still make the Premium Box show
                                    # "TRIGGERED!" with that blocked signal's
                                    # (possibly stale) Entry/SL/Target.
                                    _ce_reg_data["registered"] = _register_live_alert(
                                        _reg_ce_contract, ce_strat, ce_sig, ana,
                                        min_acc=min_accuracy_filter,
                                        df_for_conditions=ce_df)
                                    _ce_reg_data["Contract"]   = _reg_ce_contract
                                    if ce_strat == "Index_Signal":
                                        if _ce_reg_data["registered"] or api_helper.is_contract_open_today(_reg_ce_contract):
                                            st.session_state["_index_alert_candidate"] = {}
                                            st.session_state["_idx_buy_flag"] = False
                                            st.session_state["_idx_sell_flag"] = False
                                            import time as _idx_t2; st.session_state["_idx_buy_last_ts"] = _idx_t2.time()
                                        else:
                                            st.session_state["_idx_buy_flag"] = (_candidate_direction == "CE")
                                    if _reg_ce_contract != ce_target:
                                        _log(f"[StrikeMode] Alert registered on {_reg_ce_contract} "
                                             f"(shifted from ATM {ce_target})")
                                except Exception as _ce_reg_exc:
                                    _log_exc("CE_Registration", _ce_reg_exc, ce_target)
                            if _ce_reg_data["registered"]:
                                live_ce_alert = _ce_reg_data
                            elif api_helper.is_contract_open_today(_active_ce_target or ce_target):
                                # Contract is open from a PREVIOUS registration — load real state
                                # NOT the current signal (which may have corrupt SL/TGT)
                                _real_ce = st.session_state.get("open_live_alerts", {}).get(
                                    _active_ce_target or ce_target)
                                if _real_ce:
                                    live_ce_alert = _real_ce
                            else:
                                # Signal was blocked — show warning in Premium Box
                                # v92 FIX: use the REAL rejection reason (see PE-side fix above)
                                _ce_block_reason = _LAST_REJECTION_REASON.get(
                                    _active_ce_target or ce_target,
                                    "SL > Entry" if _ce_reg_data.get("Stop Loss", 0) >= _ce_reg_data.get("Entry", 1)
                                    else "Invalid signal"
                                )
                                st.session_state["_ce_signal_blocked"] = (
                                    f"⚠️ Signal BLOCKED: {_ce_block_reason} "
                                    f"(Entry ₹{_ce_reg_data.get('Entry',0):.2f}, "
                                    f"SL ₹{_ce_reg_data.get('Stop Loss',0):.2f}, "
                                    f"TGT ₹{_ce_reg_data.get('Target',0):.2f})"
                                )
                    # ── Index-driven PE signal (fires even when pe_df is empty) ──────
                    # BUG WAS: synthetic PE was inside 'if not pe_df.empty' — if DB had no
                    # candle data for the new PE contract, pe_df was empty → block skipped
                    # entirely → SELL signals never generated PE option alerts.
                    # FIX: run option strategy on candle data if available, THEN apply index
                    # override. Both paths converge on the same registration call.
                    if pe_ltp and pe_ltp > 0:
                        pe_strat, pe_sig = (None, {})
                        if not pe_df.empty:
                            pe_strat, pe_sig = _best_option_signal(pe_df, pe_ltp, pe_target, "PE")
                            if pe_strat and pe_sig.get("action") in ("BUY", "SELL"):
                                pe_sig = _decorate_signal_for_admission(
                                    pe_sig,
                                    contract=_active_pe_target or pe_target,
                                    option_type="PE",
                                    candidate_state=_index_candidate,
                                    signal_text=_index_signal_text,
                                    symbol=_selected_symbol,
                                    timeframe=_selected_tf,
                                )
                            open_alert_updates[pe_target] = (pe_df, pe_sig, pe_ltp)

                        # Synthetic index-driven PE: SELL on index → BUY the PE option
                        if not (pe_strat and pe_sig.get("action") in ("BUY","SELL")):
                            if _index_says_sell and _auto_pilot_on:
                                import time as _t_pe_idx
                                pe_strat = "Index_Signal"
                                pe_sig   = {
                                    "action":         "BUY",
                                    "signal":         f"📊 {_index_signal_text} → BUY PE",
                                    "entry":          pe_ltp,
                                    "sl":             round(pe_ltp * 0.50, 2),
                                    "target":         round(pe_ltp * 1.25,  2),
                                    "_generated_at":  _t_pe_idx.time(),
                                }
                                pe_sig = _decorate_signal_for_admission(
                                    pe_sig,
                                    contract=_active_pe_target or pe_target,
                                    option_type="PE",
                                    candidate_state=_index_candidate,
                                    signal_text=_index_signal_text,
                                    symbol=_selected_symbol,
                                    timeframe=_selected_tf,
                                )
                                _log(f"[IndexDriven] PE alert from SELL signal: "
                                     f"entry=₹{pe_ltp} sl=₹{pe_sig['sl']} tgt=₹{pe_sig['target']}")

                        if pe_strat and pe_sig.get("action") in ("BUY","SELL"):
                            ana = _build_option_analysis(pe_df, pe_sig, live_price=pe_ltp)
                            _pe_reg_data = {"Strategy": pe_strat,
                                             "Signal": pe_sig.get("signal",""),
                                             "Entry": pe_sig.get("entry", pe_ltp or 0),
                                             "Current Price": pe_ltp,
                                             "Stop Loss": pe_sig.get("sl", 0),
                                             "Target": pe_sig.get("target", 0),
                                             "analysis": ana,
                                             "price_source": pe_src,
                                             "registered": False}
                            _pe_stale = pe_src.startswith("DB(stale") and _pe_db_age > 10
                            if _pe_stale:
                                _log_signal_rejection(pe_target, pe_strat, pe_sig,
                                    f"Stale price guard: entry from DB cache {_pe_db_age:.0f}m old — "
                                    f"would register wrong entry ₹{pe_ltp:.2f}. Skipping.")
                            else:
                                try:
                                    _reg_pe_contract = _active_pe_target or pe_target
                                    # v79 FIX: same as the CE side above — only
                                    # mark registered=True on actual success.
                                    _pe_reg_data["registered"] = _register_live_alert(
                                        _reg_pe_contract, pe_strat, pe_sig, ana,
                                        min_acc=min_accuracy_filter,
                                        df_for_conditions=pe_df)
                                    _pe_reg_data["Contract"]   = _reg_pe_contract
                                    if pe_strat == "Index_Signal":
                                        if _pe_reg_data["registered"] or api_helper.is_contract_open_today(_reg_pe_contract):
                                            st.session_state["_index_alert_candidate"] = {}
                                            st.session_state["_idx_buy_flag"] = False
                                            st.session_state["_idx_sell_flag"] = False
                                            import time as _idx_t3; st.session_state["_idx_sell_last_ts"] = _idx_t3.time()
                                        else:
                                            st.session_state["_idx_sell_flag"] = (_candidate_direction == "PE")
                                    if _reg_pe_contract != pe_target:
                                        _log(f"[StrikeMode] PE alert registered on {_reg_pe_contract} "
                                             f"(shifted from ATM {pe_target})")
                                except Exception as _pe_reg_exc:
                                    _log_exc("PE_Registration", _pe_reg_exc, pe_target)
                            if _pe_reg_data["registered"]:
                                live_pe_alert = _pe_reg_data
                            elif api_helper.is_contract_open_today(_active_pe_target or pe_target):
                                _real_pe = st.session_state.get("open_live_alerts", {}).get(
                                    _active_pe_target or pe_target)
                                if _real_pe:
                                    live_pe_alert = _real_pe
                            else:
                                # v92 FIX: this used to guess the block reason from a
                                # crude "SL >= Entry" check, producing a generic and
                                # frequently WRONG message ("Invalid signal") even when
                                # the real reason was cooldown, the accuracy filter, or
                                # the live-confidence gate — all of which already log
                                # their real reason via _log_signal_rejection(), just
                                # never surfaced here. Use that real reason now.
                                _pe_block_reason = _LAST_REJECTION_REASON.get(
                                    _active_pe_target or pe_target,
                                    "SL > Entry" if _pe_reg_data.get("Stop Loss", 0) >= _pe_reg_data.get("Entry", 1)
                                    else "Invalid signal"
                                )
                                st.session_state["_pe_signal_blocked"] = (
                                    f"⚠️ Signal BLOCKED: {_pe_block_reason} "
                                    f"(Entry ₹{_pe_reg_data.get('Entry',0):.2f}, "
                                    f"SL ₹{_pe_reg_data.get('Stop Loss',0):.2f}, "
                                    f"TGT ₹{_pe_reg_data.get('Target',0):.2f})"
                                )
                except Exception:
                    pass

                _refresh_open_alerts(open_alert_updates)

                # ── Store alerts in session_state for Premium Box fragment ────
                # Must happen AFTER live_ce_alert/pe_alert are fully computed above.
                st.session_state["_live_ce_alert"] = live_ce_alert
                st.session_state["_live_pe_alert"] = live_pe_alert
                st.session_state["_live_ce_target"] = ce_target
                st.session_state["_live_pe_target"] = pe_target
                st.session_state["_live_ce_src"]    = ce_src
                st.session_state["_live_pe_src"]    = pe_src

                # ── ATM Options Radar — rendered directly above Premium Box (v78) ──
                _atm_radar_fragment()

                # ── Premium Box — @st.fragment(run_every=2) ──────────────────────
                # Live CE/PE prices, status, and active alert metrics.
                # Updates every 2s independently without any page rebuild.
                _premium_box_fragment()

            else:
                st.warning("ATM options not found. Use **🗂️ Refresh Token Map** in sidebar.")

            _render_open_alerts()
            _render_alert_log_fragment()

            # ── Alert Lifecycle Audit Table ──────────────────────────────────
            # UUID → DB → Guardian → Telegram → UI trace for every alert today.
            # Answers: "why did the Telegram fire but not show in the table?"
            with st.expander("🔬 Alert Lifecycle Audit (UUID Trace)", expanded=False):
                st.caption(
                    "Traces each alert through 5 stages. Any FAILED stage explains "
                    "a missing contract row or missing Telegram notification."
                )
                try:
                    _lifecycle_rows = api_helper.get_alert_lifecycle()
                    if _lifecycle_rows:
                        # Pivot: UUID → {stage: status}
                        _uuid_pivot = {}
                        for _lr in reversed(_lifecycle_rows):
                            _u = _lr["UUID"]
                            if _u not in _uuid_pivot:
                                _uuid_pivot[_u] = {
                                    "UUID": _u,
                                    "Contract": _lr["Contract"],
                                    "DB_SAVED": "—",
                                    "SESSION_UPDATED": "—",
                                    "GUARDIAN_STARTED": "—",
                                    "TELEGRAM_SENT": "—",
                                    "First Seen": _lr["Time"],
                                }
                            stage = _lr["Stage"]
                            status = _lr["Status"]
                            icon = "✅" if status == "OK" else "❌"
                            if stage in _uuid_pivot[_u]:
                                _uuid_pivot[_u][stage] = icon
                            _uuid_pivot[_u]["First Seen"] = _lr["Time"]

                        _audit_df = pd.DataFrame(list(_uuid_pivot.values()))
                        # Rename for display
                        _audit_df = _audit_df.rename(columns={
                            "DB_SAVED": "DB",
                            "SESSION_UPDATED": "Session",
                            "GUARDIAN_STARTED": "Guardian",
                            "TELEGRAM_SENT": "Telegram",
                        })
                        st.dataframe(
                            _audit_df[["UUID","Contract","DB","Session","Guardian","Telegram","First Seen"]],
                            width='stretch',
                            height=min(300, 50 + 36 * len(_audit_df))
                        )
                        # Highlight any broken pipelines
                        _failed = [r for r in _lifecycle_rows if r["Status"] == "FAILED"]
                        if _failed:
                            st.error(f"⚠️ {len(_failed)} stage failure(s) detected:")
                            for _f in _failed[:5]:
                                st.caption(f"  UUID {_f['UUID']} — {_f['Stage']}: {_f['Detail']}")
                        else:
                            st.success("✅ All alert stages completed successfully today")
                    else:
                        st.info("No alerts today — lifecycle log is empty", icon="📭")
                except Exception as _ae:
                    st.caption(f"Audit log unavailable: {_ae}")

            # ── Exception Dashboard ──────────────────────────────────────────
            # Shows the last 20 errors surfaced from critical paths.
            # Replaces "except Exception: pass" — errors are now visible here.
            _err_list = list(_ERR_RING)
            _err_label = (f"🔴 {len(_err_list)} recent error{'s' if len(_err_list) != 1 else ''}"
                          if _err_list else "✅ Error Log (clean)")
            with st.expander(_err_label, expanded=bool(_err_list)):
                if _err_list:
                    st.caption(
                        "These are errors from critical paths that were previously "
                        "silently swallowed. Use Source + Type to pinpoint failures."
                    )
                    for _idx, _er in enumerate(reversed(_err_list[-20:]), 1):
                        _clr = "#f87171" if "FAILED" in _er.get("source","").upper() else "#fbbf24"
                        st.markdown(
                            f'<div style="background:#0d1117;border-left:3px solid {_clr};'
                            f'padding:4px 8px;margin:2px 0;font-size:0.72rem;font-family:monospace">'
                            f'<b style="color:{_clr}">[{_er["ts"]}] {_er["source"]}</b> — '
                            f'<b>{_er["type"]}</b>: {_er["msg"]}'
                            + (f'<br><span style="color:#6e7681">{_er["extra"]}</span>'
                               if _er.get("extra") else "")
                            + "</div>",
                            unsafe_allow_html=True
                        )
                    if st.button("🗑️ Clear Error Log", key="clear_err_log"):
                        _ERR_RING.clear()
                        _safe_rerun()
                else:
                    st.success("✅ No errors recorded in this session")

            # ── Inline API log expander ────────────────────────────────────────
            with st.expander("📋 Live API Log", expanded=False):
                logs = api_helper.get_retry_logs(50)
                if logs:
                    for line in logs:
                        color = ("#34d399" if any(x in line for x in ["SUCCESS","OK","saved","got "]) else
                                 "#f87171" if any(x in line for x in ["Error","FAILED","Exception","failed"]) else
                                 "#fbbf24")
                        st.markdown(
                            f'<div style="font-size:0.73rem;font-family:JetBrains Mono,monospace;color:{color};padding:1px 0">{line}</div>',
                            unsafe_allow_html=True,
                        )
                else:
                    st.caption("No API calls logged yet.")

    else:
        st.warning("⏸️ AUTO-PILOT is OFF. Toggle it in the sidebar to start scanning.")

    # ── Guardian Analytics ──────────────────────────────────────────────────
    with st.expander("📊 Guardian Analytics — Trade History", expanded=False):
        _render_guardian_analytics()


# ══════════════════════════════════════════════════════════════════════════════
# TAB 2 — CHART
# ══════════════════════════════════════════════════════════════════════════════
with tab2:
    st.markdown(f"### 📊 Chart — `{user_input}` [{selected_timeframe}]")
    chart_data = api_helper.get_data_from_db(user_input, timeframe_key=selected_timeframe)

    if not chart_data.empty:
        chart_data["EMA_9"]  = chart_data["close"].ewm(span=9,  adjust=False).mean()
        chart_data["EMA_21"] = chart_data["close"].ewm(span=21, adjust=False).mean()

        fig = make_subplots(rows=2, cols=1, shared_xaxes=True,
                            vertical_spacing=0.03, row_heights=[0.75, 0.25])
        fig.add_trace(go.Candlestick(
            x=chart_data.index,
            open=chart_data["open"], high=chart_data["high"],
            low=chart_data["low"],  close=chart_data["close"],
            name="Price",
            increasing_line_color="#34d399", decreasing_line_color="#f87171",
        ), row=1, col=1)
        fig.add_trace(go.Scatter(x=chart_data.index, y=chart_data["EMA_9"],
                                 name="EMA 9",  line=dict(color="#60a5fa", width=1)), row=1, col=1)
        fig.add_trace(go.Scatter(x=chart_data.index, y=chart_data["EMA_21"],
                                 name="EMA 21", line=dict(color="#a78bfa", width=1)), row=1, col=1)
        fig.add_trace(go.Bar(
            x=chart_data.index, y=chart_data["volume"], name="Volume",
            marker_color=np.where(chart_data["close"] >= chart_data["open"], "#34d399", "#f87171"),
        ), row=2, col=1)
        fig.update_layout(template="plotly_dark", height=460,
                          margin=dict(l=10,r=10,t=10,b=10),
                          xaxis_rangeslider_visible=False,
                          paper_bgcolor="#080b10", plot_bgcolor="#0d1117",
                          legend=dict(orientation="h", yanchor="bottom", y=1.01))
        fig.update_xaxes(gridcolor="#21262d", showgrid=True)
        fig.update_yaxes(gridcolor="#21262d", showgrid=True)
        st.plotly_chart(fig, width='stretch')
    else:
        st.info("No chart data. Click **Sync Feed** in the sidebar first.")


# ══════════════════════════════════════════════════════════════════════════════
# TAB 3 — BACKTESTER
# ══════════════════════════════════════════════════════════════════════════════
with tab3:
    st.subheader("🕰️ Premium Backtester")

    col_a, col_b, col_c = st.columns(3)
    with col_a:
        bt_symbol    = st.selectbox("Symbol:", ["NIFTY 50","BANK NIFTY","FINNIFTY"], key="bt_sym")
        bt_timeframe = st.selectbox("Timeframe:", VALID_TIMEFRAMES, index=1, key="bt_tf")
        bt_days      = st.slider("Lookback (days):", 5, 60, 20, 5,
                                  help="Calendar days to fetch. More days = more backtest trades.")
    with col_b:
        trade_mode = st.radio("P&L Mode:", ["Lots","Capital (₹)"], horizontal=True)
        if trade_mode == "Lots":
            qty_input = st.number_input("Lots:", 1, 100, 1)
            capital   = 0
        else:
            qty_input = 0
            capital   = st.number_input("Capital (₹):", 10_000, 10_000_000, 50_000, step=10_000)
    with col_c:
        sl_mult  = st.number_input("SL Multiplier (×ATR):", 0.5, 5.0, 1.2, 0.1)
        tgt_rr   = st.number_input("Target R:R:", 1.0, 10.0, 3.0, 0.5)
        max_bars = st.number_input("Max Hold (bars):", 5, 100, 30)

    if st.button("📥 Fetch Latest Historical Data", width='stretch'):
        with st.spinner(f"Downloading {bt_days} days of {bt_timeframe} data for {bt_symbol}..."):
            ok, msg = api_helper.fetch_and_save_historical_data(bt_symbol, timeframe_key=bt_timeframe, days=bt_days)
        if ok:
            st.success(f"✅ {msg}")
        else:
            cs = api_helper.get_connection_status()
            st.error(f"❌ {msg}")
            if cs.get("state") != "connected":
                st.warning(f"API not connected: {cs.get('message','')} — use Test Connection in sidebar.")
        _safe_rerun()

    LOT_SIZE = 50

    def calc_pnl(entry, exit_p, mode, qty, cap):
        if entry == 0:
            return 0.0
        # Gross P&L
        if mode == "Lots":
            gross = (exit_p - entry) * qty * LOT_SIZE
        else:
            gross = (exit_p - entry) * (cap / entry)
        # Subtract AngelOne F&O charges (round-trip)
        lots_used = qty if mode == "Lots" else max(1, int(cap / entry / LOT_SIZE))
        try:
            ch    = calculate_fo_charges(entry, exit_p, lots=lots_used, lot_size=LOT_SIZE)
            net   = gross - ch["total"]
        except Exception:
            net = gross   # fallback: no charges deduction
        return round(net, 2)

    if st.button("🚀 Run Premium Backtest", width='stretch'):
        with st.spinner("Running backtest — signals on NIFTY 50 index, prices on option candle data..."):
            # ── Load NIFTY 50 index data (primary signal engine) ────────────
            spot_df = api_helper.get_data_from_db(bt_symbol, bt_timeframe)
            if spot_df.empty:
                with st.spinner(f"Fetching {bt_symbol} data first..."):
                    api_helper.fetch_and_save_historical_data(bt_symbol, timeframe_key=bt_timeframe, days=bt_days)
                spot_df = api_helper.get_data_from_db(bt_symbol, bt_timeframe)

            if spot_df.empty:
                st.error(f"No data for {bt_symbol} [{bt_timeframe}]. Use **📥 Fetch Latest Historical Data** above.")
            else:
                # ── Identify current-series ATM contracts ────────────────────
                # Using the most recent spot to find the active contract.
                # The hybrid backtester computes per-bar ATM strike labels from
                # the index candle at each signal timestamp.
                spot_val = spot_df["close"].iloc[-1]
                ce_t, pe_t = api_helper.get_atm_options(bt_symbol, spot_val)

                # ── Fetch option historical data ─────────────────────────────
                with st.spinner(f"Fetching {bt_days}d of CE data ({ce_t})..."):
                    api_helper.fetch_and_save_historical_data(ce_t, timeframe_key=bt_timeframe, days=bt_days)
                with st.spinner(f"Fetching {bt_days}d of PE data ({pe_t})..."):
                    api_helper.fetch_and_save_historical_data(pe_t, timeframe_key=bt_timeframe, days=bt_days)

                ce_df = api_helper.get_data_from_db(ce_t, bt_timeframe)
                pe_df = api_helper.get_data_from_db(pe_t, bt_timeframe)



                # ── Hybrid backtest: signals on index, prices on options ──────
                all_hist = strategies.run_hybrid_backtest(
                    spot_df   = spot_df,
                    ce_df     = ce_df   if not ce_df.empty else None,
                    pe_df     = pe_df   if not pe_df.empty else None,
                    ce_name   = ce_t,
                    pe_name   = pe_t,
                    max_hold_bars = max_bars,
                    sl_multiplier = sl_mult,
                    target_rr     = tgt_rr,
                    lot_size      = LOT_SIZE,
                    lots          = qty_input if trade_mode == "Lots" else 1,
                )

                if not all_hist:
                    st.warning("No trades generated. Try wider timeframe or more days.")
                else:
                    df = pd.DataFrame(all_hist)
                    # ── Data source note ──────────────────────────────────────
                    st.caption(
                        f"📊 **How results are generated:** Signal detection ran on **{bt_symbol}** "
                        f"5-minute index candles ({bt_days} calendar days). "
                        f"All entry/exit prices are from the **{ce_t}** and **{pe_t}** "
                        f"historical candle data — the current active contracts. "
                        f"Pricing is consistent per contract; May dates reflect that contract "
                        f"trading at ~30 days to expiry (higher premium) vs June (near expiry)."
                    )
                    df["Net P&L (₹)"]   = df.apply(lambda r: calc_pnl(
                            float(str(r.get("Entry") or 0).replace("₹","").replace(",","") or 0),
                            float(str(r.get("Exit")  or r.get("Entry") or 0).replace("₹","").replace(",","") or 0),
                            trade_mode, qty_input, capital), axis=1)
                    df["Cumulative P&L"] = df["Net P&L (₹)"].cumsum().round(2)

                    total     = len(df)
                    # Ensure Status column exists (hybrid backtest sets it; fallback for old format)
                    if "Status" not in df.columns:
                        df["Status"] = df.apply(
                            lambda r: "WIN" if (r.get("Exit",0) or 0) > (r.get("Entry",0) or 0) else "LOSS",
                            axis=1)
                    # Ensure Status column exists (hybrid backtest sets it; fallback for old format)
                    if "Status" not in df.columns:
                        df["Status"] = df.apply(
                            lambda r: "WIN" if float(str(r.get("Exit") or 0).replace(",","") or 0) >
                                               float(str(r.get("Entry") or 0).replace(",","") or 0)
                                      else "LOSS", axis=1)
                    # Ensure Status column exists before grouping
                    if "Status" not in df.columns:
                        entry_col = "Entry" if "Entry" in df.columns else df.columns[0]
                        exit_col  = "Exit"  if "Exit"  in df.columns else df.columns[0]
                        df["Status"] = df.apply(
                            lambda r: "WIN" if float(str(r.get("Exit") or 0).replace(",","") or 0) >
                                               float(str(r.get("Entry") or 0).replace(",","") or 0)
                                      else "LOSS", axis=1)
                    wins      = (df["Status"]=="WIN").sum()
                    losses    = (df["Status"]=="LOSS").sum()
                    win_pct   = wins/total*100 if total else 0
                    total_pnl = df["Net P&L (₹)"].sum()
                    avg_trade = df["Net P&L (₹)"].mean()
                    cum = df["Net P&L (₹)"].cumsum().values
                    max_dd = float(abs(min(cum - np.maximum.accumulate(cum)))) if len(cum) else 0

                    m1,m2,m3,m4,m5,m6 = st.columns(6)
                    m1.metric("Total Trades", total)
                    m2.metric("Win Rate",     f"{win_pct:.1f}%")
                    m3.metric("Wins/Losses",  f"{wins}/{losses}")
                    m4.metric("Total P&L",    f"₹{total_pnl:,.2f}")
                    m5.metric("Avg/Trade",    f"₹{avg_trade:,.2f}")
                    m6.metric("Max Drawdown", f"₹{max_dd:,.2f}")
                    st.divider()



                    st.dataframe(df.drop(columns=["raw_time"], errors="ignore"), width='stretch', height=280)

                    st.markdown("#### Strategy Breakdown")
                    grp = df.groupby("Strategy").agg(Trades=("Status","count"), Wins=("Status",lambda x:(x=="WIN").sum()), Total_PnL=("Net P&L (₹)","sum"), Avg_PnL=("Net P&L (₹)","mean")).reset_index()
                    grp["Win %"]    = (grp["Wins"]/grp["Trades"]*100).round(1).astype(str)+"%"
                    grp["Total P&L"] = grp["Total_PnL"].round(2)
                    grp["Avg P&L"]   = grp["Avg_PnL"].round(2)
                    st.dataframe(grp[["Strategy","Trades","Win %","Total P&L","Avg P&L"]], width='stretch')


# ══════════════════════════════════════════════════════════════════════════════
# TAB 5 — MARKET INTELLIGENCE ENGINE (all 7 modules)
# ══════════════════════════════════════════════════════════════════════════════
with tab4:
    st.markdown("### 🧠 Market Intelligence Engine — 7 modules on **CE/PE contract data**")
    st.caption("All 7 modules analyse the actual options contract candles (CE or PE) — not the spot index.")

    mi_c1, mi_c2, mi_c3, mi_c4 = st.columns(4)
    mi_underlying = mi_c1.selectbox("Underlying", ["NIFTY 50","BANK NIFTY","FINNIFTY"], key="mi_underlying")
    mi_tf         = mi_c2.selectbox("Timeframe", VALID_TIMEFRAMES,
                                     index=VALID_TIMEFRAMES.index(selected_timeframe), key="mi_tf")
    mi_opt        = mi_c3.radio("Option type", ["CE","PE"], horizontal=True, key="mi_opt")
    mi_entry      = mi_c4.number_input("Entry price (0=no trade)", 0.0, 999999.0, 0.0, 50.0, key="mi_entry")

    mi_c5, mi_c6, mi_c7 = st.columns(3)
    mi_strike = mi_c5.number_input("Strike (0=auto ATM)", 0, 100000, 0, 50, key="mi_strike")
    mi_dte    = mi_c6.number_input("Days to expiry", 1, 60, 7, key="mi_dte")
    mi_trade  = mi_c7.radio("Trade direction", ["BUY","SELL"], horizontal=True, key="mi_trade")

    if st.button("▶ Run Full Analysis on Options Contract", width='stretch', key="run_mi"):
        # Resolve spot price to find ATM
        _spot_df_mi = api_helper.get_data_from_db(mi_underlying, timeframe_key=mi_tf)
        if _spot_df_mi.empty:
            st.warning(f"No spot data for {mi_underlying}. Sync first.")
        else:
            _spot_mi = float(_spot_df_mi["close"].iloc[-1])
            _step    = 100 if "BANK" in mi_underlying.upper() else 50
            _atm     = int(round(_spot_mi / _step) * _step)
            _k       = mi_strike if mi_strike > 0 else _atm

            # Resolve option symbol (e.g. NIFTY09JUN2623400CE)
            _pfx     = "BANKNIFTY" if "BANK" in mi_underlying.upper() else                        "FINNIFTY"  if "FIN"  in mi_underlying.upper() else "NIFTY"
            _exp_data = api_helper.get_nfo_dropdown_data(_pfx, future_only=True)
            _exp      = _exp_data["expiries"][0] if _exp_data["expiries"] else ""
            _opt_sym  = f"{_pfx}{_exp}{_k}{mi_opt}" if _exp else ""

            if not _opt_sym:
                st.error("Could not resolve option symbol. Refresh Token Map in sidebar.")
            else:
                st.info(f"Running analysis on: **{_opt_sym}** | Spot: ₹{_spot_mi:,.2f}")

                # Fetch options candle data
                with st.spinner(f"Fetching {_opt_sym} candles..."):
                    api_helper.fetch_and_save_historical_data(_opt_sym, timeframe_key=mi_tf, days=15)
                _mi_df = api_helper.get_data_from_db(_opt_sym, timeframe_key=mi_tf)

                if _mi_df.empty:
                    st.error(f"No data for {_opt_sym} after fetch. Try refreshing Token Map.")
                else:
                    with st.spinner(f"Running all 7 modules on {_opt_sym}..."):
                        try:
                            from market_intelligence import run_all_modules
                            _live_p, _live_src = _get_live_price_cache_first(
                                _opt_sym, max_ws_age=30.0, allow_rest=True)
                            _mi = run_all_modules(
                                _mi_df,
                                spot_price   = _live_p or float(_mi_df["close"].iloc[-1]),
                                strike       = _k,
                                days_to_expiry = mi_dte,
                                option_type  = mi_opt,
                                entry_price  = mi_entry if mi_entry > 0 else 0.0,
                                trade_type   = mi_trade,
                            )
                            st.session_state["_last_mi"]        = _mi
                            st.session_state["_last_mi_spot"]   = _spot_mi
                            st.session_state["_last_mi_strike"] = _k
                            st.session_state["_last_mi_sym"]    = _opt_sym
                            st.session_state["_last_mi_live_p"] = _live_p or float(_mi_df["close"].iloc[-1])
                            st.session_state["_last_mi_df"]     = _mi_df   # for Trend Energy / Decay
                        except Exception as _e:
                            st.error(f"Market intelligence error: {_e}")

    _mi = st.session_state.get("_last_mi")
    if _mi:
        _spot   = st.session_state.get("_last_mi_spot", 0)
        _k      = st.session_state.get("_last_mi_strike", 0)
        _mi_sym = st.session_state.get("_last_mi_sym", "")
        _mi_lp  = st.session_state.get("_last_mi_live_p", 0)

        if _mi_sym:
            st.success(f"📊 Showing data for **{_mi_sym}** | LTP: ₹{_mi_lp:,.2f} | Spot: ₹{_spot:,.2f}")

        # ── Row: key scores ───────────────────────────────────────────────────
        r1, r2, r3, r4, r5, r6 = st.columns(6)
        _ms = _mi.get("structure", {})
        _ts = _mi.get("trend_strength", {})
        _cf = _mi.get("confidence", {})
        r1.metric("Structure Phase", _ms.get("phase","—"))
        r2.metric("Structure Score", f"{_ms.get('score',0)}/100")
        r3.metric("Bull Score",      f"{_ts.get('bull_score',0)}/100")
        r4.metric("Trend",           _ts.get("label","—"))
        r5.metric("Confidence",      f"{_cf.get('confidence',0)}/100")
        r6.metric("Tier",            _cf.get("tier","—"))

        # ── Trend Energy + Momentum Decay ─────────────────────────────────────
        _mi_df_cache = st.session_state.get("_last_mi_df")
        if _mi_df_cache is None:
            _mi_df_cache = api_helper.get_data_from_db(
                st.session_state.get("_last_mi_sym", ""), "5m"
            )
        if _mi_df_cache is not None and not _mi_df_cache.empty:
            try:
                from market_intelligence import calculate_trend_energy, calculate_momentum_decay
                _te_mi = calculate_trend_energy(_mi_df_cache)
                _md_mi = calculate_momentum_decay(_mi_df_cache)
                te_c = "#34d399" if _te_mi.get("energy",50)>=60 else "#f59e0b" if _te_mi.get("energy",50)>=40 else "#f87171"
                md_c = "#34d399" if _md_mi.get("decay_score",0)<35 else "#f59e0b" if _md_mi.get("decay_score",0)<55 else "#f87171"
                with st.expander(
                    f"⚡ Trend Energy: {_te_mi.get('energy',0)}/100 ({_te_mi.get('label','—')})  |  "
                    f"💀 Momentum Decay: {_md_mi.get('decay_score',0)}/100 ({_md_mi.get('label','Healthy')})",
                    expanded=_te_mi.get("block_entry") or _md_mi.get("exit_signal")
                ):
                    t1c,t2c,t3c,t4c = st.columns(4)
                    t1c.metric("Trend Energy", f"{_te_mi.get('energy',0)}/100")
                    t2c.metric("ADX",    f"{_te_mi.get('adx',0):.0f}")
                    t3c.metric("Decay",  f"{_md_mi.get('decay_score',0)}/100")
                    t4c.metric("EMA Slope", f"{_md_mi.get('ema_slope',0):+.3f}%")
                    if _te_mi.get("block_entry"):
                        st.error(f"🚫 SIDEWAYS: {_te_mi.get('summary','')}")
                    if _md_mi.get("exit_signal"):
                        st.warning(f"⚠ DECAY EXIT: {_md_mi.get('summary','')}")

                    # Trend energy components
                    te_comps = _te_mi.get("components", {})
                    if te_comps:
                        cc = st.columns(4)
                        for ci,(cname,cdata) in enumerate(te_comps.items()):
                            cc[ci].metric(cname, f"{cdata['points']}/25",
                                         f"{cdata['value']}{cdata.get('unit','')}")
            except Exception:
                pass

        # ── Module 1: Market Structure ────────────────────────────────────────
        with st.expander(f"📐 Module 1 — Market Structure: {_ms.get('phase','—')} ({_ms.get('score',0)}/100)", expanded=True):
            m1c1, m1c2 = st.columns(2)
            m1c1.metric("SH Label", _ms.get("sh_label","—"))
            m1c2.metric("SL Label", _ms.get("sl_label","—"))
            if _ms.get("breakout", {}).get("alert"):
                st.warning(f"⚡ {_ms['breakout']['message']}")
            st.caption(_ms.get("summary",""))

        # ── Module 2: OI ─────────────────────────────────────────────────────
        _oi = _mi.get("oi", {})
        with st.expander(f"📊 Module 2 — OI Activity: {_oi.get('activity','—')} | {_oi.get('bias','—')}", expanded=True):
            m2c1, m2c2, m2c3 = st.columns(3)
            m2c1.metric("Activity",  _oi.get("activity","—"))
            m2c2.metric("Vol Ratio", f"{_oi.get('vol_ratio',0):.2f}×")
            m2c3.metric("Signal",    _oi.get("signal","—"))
            st.caption(_oi.get("summary",""))

        # ── Module 3: Greeks ─────────────────────────────────────────────────
        _gk = _mi.get("greeks", {})
        with st.expander(f"🔢 Module 3 — Greeks: {mi_opt} | {_gk.get('moneyness','—')} | IV {_gk.get('iv_pct',0):.1f}%"):
            if _gk.get("valid"):
                m3c1,m3c2,m3c3,m3c4,m3c5 = st.columns(5)
                m3c1.metric("Delta", f"{_gk.get('delta',0):.3f}")
                m3c2.metric("Gamma", f"{_gk.get('gamma',0):.5f}")
                m3c3.metric("Theta", f"₹{_gk.get('theta',0):.2f}/d")
                m3c4.metric("Vega",  f"₹{_gk.get('vega',0):.2f}/1%")
                m3c5.metric("IV Est",f"{_gk.get('iv_pct',0):.1f}%")
                st.caption(f"Spot ₹{_spot:,.2f} | Strike ₹{_k:,.2f} | DTE {mi_dte}d | {_gk.get('gamma_signal','')}")
            else:
                st.caption("Greeks unavailable — provide valid spot/strike.")

        # ── Module 4: VWAP ───────────────────────────────────────────────────
        _inst     = _mi.get("institutional", {})
        _vwap_v   = float(_inst.get("current_vwap")    or 0)
        _vwap_pct = float(_inst.get("price_vs_vwap_pct") or 0)
        with st.expander(f"🏦 Module 4 — Institutional: VWAP ₹{_vwap_v:,.2f} | {_vwap_pct:+.2f}%"):
            m4c1,m4c2,m4c3,m4c4 = st.columns(4)
            m4c1.metric("VWAP", f"₹{_vwap_v:,.2f}")
            m4c2.metric("POC",  f"₹{float(_inst['poc']):,.2f}"  if _inst.get("poc") else "—")
            m4c3.metric("VAH",  f"₹{float(_inst['vah']):,.2f}"  if _inst.get("vah") else "—")
            m4c4.metric("VAL",  f"₹{float(_inst['val']):,.2f}"  if _inst.get("val") else "—")
            if _inst.get("pullback_signal"):
                st.success("🔔 VWAP Pullback Signal — potential long entry at support")
            st.caption(_inst.get("summary",""))

        # ── Module 5: Trend Strength ─────────────────────────────────────────
        _ts = _mi.get("trend_strength", {})
        with st.expander(f"📈 Module 5 — Trend Strength: {_ts.get('label','—')} ({_ts.get('bull_score',0)}/100)"):
            # Score bar
            bs = _ts.get("bull_score", 50)
            bar_color = "#34d399" if bs >= 65 else "#f59e0b" if bs >= 45 else "#f87171"
            st.markdown(
                f'<div class="score-bar-bg"><div class="score-bar-fill" style="width:{bs}%;background:{bar_color}"></div></div>',
                unsafe_allow_html=True,
            )
            comps = _ts.get("components", {})
            if comps:
                cc = st.columns(len(comps))
                for ci, (cname, cdata) in enumerate(comps.items()):
                    cc[ci].metric(cname, f"{cdata['points']}/20", f"{cdata['value']}{cdata.get('unit','')}")
            st.caption(_ts.get("summary",""))

        # ── Module 6: Confidence ─────────────────────────────────────────────
        _cf = _mi.get("confidence", {})
        tier_colors = {"Very High Probability":"#34d399","High Probability":"#34d399",
                       "Medium Probability":"#f59e0b","Avoid":"#f87171"}
        tier_c = tier_colors.get(_cf.get("tier",""), "#8b949e")
        with st.expander(f"🎯 Module 6 — Confidence: {_cf.get('option_type','')}{_cf.get('confidence',0)}/100 — {_cf.get('tier','')}"):
            factors = _cf.get("factors", {})
            if factors:
                fc = st.columns(len(factors))
                for fi, (fname, fdata) in enumerate(factors.items()):
                    icon = "✅" if fdata.get("pass") else "❌"
                    fc[fi].metric(fname, f"{icon} {fdata['points']}/20", fdata.get("status","")[:25])
            m6c1,m6c2,m6c3 = st.columns(3)
            m6c1.metric("5m Move",  f"±₹{float(_cf.get('expected_5m')  or 0):.0f}")
            m6c2.metric("15m Move", f"±₹{float(_cf.get('expected_15m') or 0):.0f}")
            m6c3.metric("ATR",      f"₹{float(_cf.get('atr') or 0):.2f}")
            st.markdown(f'<p style="color:{tier_c};font-weight:700">{_cf.get("summary","")}</p>', unsafe_allow_html=True)

        # ── Module 7: Exit Engine ─────────────────────────────────────────────
        _ex = _mi.get("exit", {})
        with st.expander(f"🚪 Module 7 — Exit: {_ex.get('summary','Standby')}"):
            if mi_entry > 0:
                exit_c = "#f87171" if _ex.get("should_exit") else "#34d399"
                st.markdown(f'<p style="color:{exit_c};font-size:0.85rem;font-weight:700">{_ex.get("reason","")}</p>',
                            unsafe_allow_html=True)
                conds = _ex.get("conditions", {})
                if conds:
                    _ec = st.columns(len(conds))
                    for ei, (cname, cdata) in enumerate(conds.items()):
                        icon = "❌" if cdata.get("failing") else "✅"
                        _ec[ei].metric(cname, f"{icon}", cdata.get("value","")[:20])
                ec1, ec2 = st.columns(2)
                ec1.metric("Stop Price",    f"₹{float(_ex.get('stop_price') or 0):,.2f}")
                ec2.metric("Trailing Tier", _ex.get("trailing_tier","—"))
            else:
                st.info("Set Entry Price above to activate exit monitoring.")
    else:
        st.info("Click **▶ Run Full Market Intelligence Analysis** to see all 7 modules.")


# ─────────────────────────────────────────────────────────────────────────────
# AUTO-PILOT LOOP  (must be last)
# ─────────────────────────────────────────────────────────────────────────────
# ── Rerun rate limiter — prevents WebSocket send-after-close error ────────────
# Starlette error "Unexpected ASGI message 'websocket.send', after sending
# 'websocket.close'" happens when:
#   1. Browser WebSocket closes (refresh, tab switch, brief disconnect)
#   2. Our st.rerun() fires simultaneously
#   3. Uvicorn rejects the send because the connection is already closed
#




# ─────────────────────────────────────────────────────────────────────────────
# TAB 5 — SIMULATOR
# Offline strategy replay: run the full engine on DB historical data.
# Shows every bar's decision: fired, blocked, gate reason — no live market needed.
# ─────────────────────────────────────────────────────────────────────────────
with tab5:
    st.markdown("## 🧪 Market Simulator — Offline Strategy Testing")
    st.caption(
        "Replay historical candles through the strategy engine without live market. "
        "See **every bar's decision**: which strategy fired, which gate blocked it, and why. "
        "Test cooldown, SL logic, threshold settings — all from stored DB data."
    )

    _sc1, _sc2, _sc3, _sc4 = st.columns(4)
    _ssym   = _sc1.selectbox("Symbol", ["NIFTY 50"], key="_sim_sym")
    _stf    = _sc2.selectbox("Timeframe", ["5m","15m"], key="_sim_tf2")
    _sdays  = _sc3.slider("Lookback Days", 5, 60, 30, key="_sim_days2")
    _sthr   = _sc4.slider("Alert Threshold", 1, 5, 1, key="_sim_thr2")

    _sc5, _sc6 = st.columns([2, 1])
    _sfilt  = _sc5.radio("Filter rows", ["All bars","Signals only","Registered only"],
                          index=1, horizontal=True, key="_sim_filt2")
    _sslm   = _sc6.slider("SL Multiplier", 0.5, 3.0, 1.2, 0.1, key="_sim_slm2")

    if st.button("▶ Run Simulation", type="primary", key="_run_sim2"):
        with st.spinner("Loading candles and running simulation..."):
            try:
                _sp_df = api_helper.get_data_from_db(_ssym, _stf)
                if _sp_df.empty:
                    api_helper.fetch_and_save_historical_data(_ssym, _stf, days=_sdays)
                    _sp_df = api_helper.get_data_from_db(_ssym, _stf)
                if _sp_df.empty:
                    st.error("No NIFTY 50 data in DB. Use Fetch Latest Historical Data in the BACKTESTER tab.")
                else:
                    _sv    = _sp_df["close"].iloc[-1]
                    _ce_s, _pe_s = api_helper.get_atm_options(_ssym, _sv)
                    _ce_d  = api_helper.get_data_from_db(_ce_s, _stf)
                    _pe_d  = api_helper.get_data_from_db(_pe_s, _stf)
                    if _ce_d.empty:
                        api_helper.fetch_and_save_historical_data(_ce_s, _stf, days=_sdays)
                        _ce_d = api_helper.get_data_from_db(_ce_s, _stf)
                    if _pe_d.empty:
                        api_helper.fetch_and_save_historical_data(_pe_s, _stf, days=_sdays)
                        _pe_d = api_helper.get_data_from_db(_pe_s, _stf)

                    _slog, _strades = strategies.run_debug_simulation(
                        spot_df         = _sp_df,
                        ce_df           = _ce_d if not _ce_d.empty else None,
                        pe_df           = _pe_d if not _pe_d.empty else None,
                        ce_name         = _ce_s,
                        pe_name         = _pe_s,
                        alert_threshold = _sthr,
                        sl_multiplier   = _sslm,
                        target_rr       = 3.0,
                    )
                    st.session_state["_sim_log2"]    = _slog
                    st.session_state["_sim_trades2"] = _strades
                    st.session_state["_sim_ce2"]     = _ce_s
                    st.session_state["_sim_pe2"]     = _pe_s
                    st.toast(f"✅ {len(_slog)} bars scanned, {len(_strades)} trades", icon="🧪")
            except Exception as _se:
                st.error(f"Simulation error: {_se}")
                import traceback; st.code(traceback.format_exc())

    _slog    = st.session_state.get("_sim_log2",    [])
    _strades = st.session_state.get("_sim_trades2", [])

    if _slog:
        _ce_lbl = st.session_state.get("_sim_ce2", "CE")
        _pe_lbl = st.session_state.get("_sim_pe2", "PE")

        # ── Summary row ───────────────────────────────────────────────────
        st.divider()
        _reg_c  = sum(1 for r in _slog if "REGISTERED" in str(r.get("Outcome","")))
        _blk_c  = sum(1 for r in _slog if any(x in str(r.get("Outcome",""))
                      for x in ["COOLDOWN","BLOCKED","NO PRICE"]))
        _win_c  = sum(1 for t in _strades if t.get("Status")=="WIN")
        _tot    = max(len(_strades), 1)
        _pct    = f"{_win_c/_tot*100:.0f}%  ({_win_c}/{len(_strades)})"

        m1,m2,m3,m4 = st.columns(4)
        m1.metric("📊 Bars Scanned",     len(_slog))
        m2.metric("✅ Alerts Registered", _reg_c)
        m3.metric("🚫 Signals Blocked",   _blk_c)
        m4.metric("🏆 Win Rate",           _pct)

        # ── Gate breakdown ────────────────────────────────────────────────
        _blk_rows = [r for r in _slog if any(x in str(r.get("Outcome",""))
                     for x in ["COOLDOWN","BLOCKED","NO PRICE"])]
        if _blk_rows:
            from collections import Counter as _Ctr
            _gates = _Ctr(r.get("Outcome","?") for r in _blk_rows)
            st.markdown("**🚫 Blocked Signal Breakdown:**  " +
                        "   ".join(f"`{k}`: {v}" for k,v in _gates.most_common()))

        # ── Decision log ──────────────────────────────────────────────────
        st.markdown(f"#### 📋 Signal Decision Log — {_ce_lbl} / {_pe_lbl}")
        _df_log = pd.DataFrame(_slog)
        if _sfilt == "Signals only":
            _df_log = _df_log[_df_log["Strategy"] != "—"]
        elif _sfilt == "Registered only":
            _df_log = _df_log[_df_log["Outcome"].str.contains("REGISTERED", na=False)]

        if not _df_log.empty:
            def _col_out(val):
                if "REGISTERED" in str(val): return "background-color:#1a472a;color:#90ee90"
                if "COOLDOWN"   in str(val): return "background-color:#1a3a5c;color:#87ceeb"
                if "BLOCKED"    in str(val) or "NO PRICE" in str(val): return "background-color:#5c1a1a;color:#ff9999"
                return ""
            st.dataframe(_df_log.style.map(_col_out, subset=["Outcome"]),
                         hide_index=True, width='stretch', height=400)
            st.download_button("📥 Download Signal Log", _df_log.to_csv(index=False).encode(),
                               "sim_signal_log.csv", "text/csv", key="_dl_slog")
        else:
            st.info("No signals match the current filter.")

        if _strades:
            st.divider()
            st.markdown("#### 🏦 Simulated Trade Results")
            _df_tr = pd.DataFrame(_strades)
            _kcols = [c for c in ["Entry_Time","Exit_Time","Contract","Strategy","Side",
                                   "Entry","Exit","Stop Loss","Target",
                                   "Status","Exit Reason","Bars","Profit %"] if c in _df_tr.columns]
            st.dataframe(_df_tr[_kcols], hide_index=True, width='stretch')
            st.download_button("📥 Download Trades", _df_tr[_kcols].to_csv(index=False).encode(),
                               "sim_trades.csv", "text/csv", key="_dl_str")
    else:
        st.info(
            "👆 Click **▶ Run Simulation** above to replay historical data through the full strategy engine.  \n\n"
            "**What you'll see:**  \n"
            "- Every bar where a strategy signal fired (FO_Sniper, Vol_Explosion, Momentum_Burst, Mkt_Structure)  \n"
            "- Whether each signal was registered as an alert or blocked  \n"
            "- Exactly which gate blocked it: Cooldown / No Price / SL sanity  \n"
            "- All completed trades with P&L  \n\n"
            "Use this to tune **Alert Threshold**, **SL Multiplier**, and **Cooldown** before market opens."
        )


# ══════════════════════════════════════════════════════════════════════════════
# TAB 6 — STRATEGY ENGINE (live X-ray of the 13-strategy scan cycle)
# ══════════════════════════════════════════════════════════════════════════════
# Phase 1: pure observability. Reads the matrix/timings/errors the LIVE CONTROL
# cycle already produces above — never re-runs a strategy, never changes a
# threshold or a BUY/SELL decision. If a strategy's per-condition breakdown
# isn't instrumented yet, this says so instead of fabricating a number.
with tab6:
    st.markdown("## 🧬 Strategy Engine — Live X-Ray")
    st.caption(
        "Observes the same scan cycle LIVE CONTROL runs — no strategies are re-executed here, "
        "no thresholds or signals are changed. This tab only makes the existing cycle visible."
    )

    _se = st.session_state.get("_live_strategy_signal", {})

    if not _se:
        st.info("No scan cycle has run yet. Enable Auto-Pilot in the sidebar and open **LIVE CONTROL** once "
                "so the engine executes — this tab will populate on the next cycle.")
    else:
        _se_matrix   = _se.get("matrix", {}) or {}
        _se_err      = _se.get("engine_error", "")
        _se_last_ts  = _se.get("last_cycle_ts", 0.0)
        _se_age_s    = (time.time() - _se_last_ts) if _se_last_ts else 999
        # Expected strategy count depends on Brain Mode (V1=4, V2=13) — never
        # hardcode 13, master_algo_brain() (V1) only ever populates 4 keys.
        _se_expected = 13 if "V2" in str(_se.get("strategy_mode", "V2")) else 4

        # ── Engine health strip ──────────────────────────────────────────
        if _se_err:
            st.error(f"🔴 **ENGINE ERROR on last cycle** — `{_se_err}`  \n"
                     f"All {_se_expected} strategies were skipped this cycle (exception raised before the matrix was built).",
                     icon="🚨")
        elif _se_age_s > 30:
            st.warning(f"🟡 **Engine cycle stale** — last ran {_se_age_s:.0f}s ago. "
                       f"Check Auto-Pilot / market hours / DB Writer status in the sidebar.", icon="⏱️")
        else:
            st.success(f"🟢 **Engine healthy** — last cycle {_se_age_s:.0f}s ago", icon="✅")

        h1, h2, h3, h4, h5, h6 = st.columns(6)
        h1.metric("Cycles Run",       _se.get("cycle_count", 0))
        h2.metric("Cycle Runtime",    f"{_se.get('runtime_ms', 0):.0f} ms")
        h3.metric("Candles",          _se.get("candles", 0))
        h4.metric("Data Age",         f"{_se.get('data_age_min', 0):.1f} min")
        h5.metric("Strategies Run",   f"{len(_se_matrix)}/{_se_expected}")
        h6.metric("Recent Errors",    len(_ERR_RING))

        st.divider()

        # ── Live strategy matrix ──────────────────────────────────────────
        st.markdown(f"### 📊 Live Strategy Matrix — `{_se.get('symbol','?')}` [{_se.get('timeframe','?')}]")

        if not _se_matrix:
            st.warning("Matrix is empty — either the engine errored this cycle (see banner above) "
                       "or fewer than 30 candles were available.")
        else:
            _rows = []
            try:
                _hb_snap = strategies.get_strategy_heartbeat_snapshot()
            except Exception:
                _hb_snap = {}
            _state_map = {
                "ACTIVE_SIGNAL": "🟢 ACTIVE_SIGNAL",
                "WAITING": "🟡 WAITING",
                "BLOCKED": "🟠 BLOCKED",
                "ERROR": "🔴 ERROR",
            }
            _input_map = {
                "FRESH": "🟢 FRESH",
                "STALE": "🔴 STALE",
                "INSUFFICIENT_ROWS": "🟡 INSUFFICIENT_ROWS",
                "MISSING": "🔴 MISSING",
            }
            _exec_map = {
                "HEALTHY": "🟢 HEALTHY",
                "SLOW": "🟡 SLOW",
                "FROZEN": "⚫ FROZEN",
                "STUCK": "🔴 STUCK",
                "ERROR": "🔴 ERROR",
            }
            for _sname, _d in _se_matrix.items():
                _act = _d.get("action", "WAIT")
                _status = str(_d.get("status", "RUNNING")).upper()
                _in_h = str(_d.get("input_health", "MISSING")).upper()
                _row = dict(_d)
                _hb = _hb_snap.get(_sname, {}) or {}
                if _hb.get("last_started_ts"):
                    _row["last_started_ts"] = _hb.get("last_started_ts")
                if _hb.get("last_completed_ts"):
                    _row["last_completed_ts"] = _hb.get("last_completed_ts")
                _dyn_h = strategies.get_current_execution_health(_row, now=time.time())
                _ex_h = str(_dyn_h.get("execution_health", _d.get("execution_health", "HEALTHY"))).upper()
                _last_exec_age = _dyn_h.get("last_completed_age_s")
                _state_icon = _state_map.get(_status, "🟡 WAITING")
                _setup = int(_d.get("setup_progress", 100 if _act in ("BUY", "SELL") else 0) or 0)
                _runtime = float(_d.get("runtime_ms", 0) or 0)
                _rows_used = _d.get("rows_processed", "?")
                _rows_req = _d.get("required_rows", "?")
                _bias = str(_d.get("direction_bias", "NEUTRAL") or "NEUTRAL").upper()
                _detail_bits = []
                for _k in ("score", "phase", "vol_ratio", "pct_chg", "total_move"):
                    if _k in _d:
                        _v = _d[_k]
                        _detail_bits.append(f"{_k}={_v:.2f}" if isinstance(_v, float) else f"{_k}={_v}")
                _missing = str(_d.get("missing_conditions", "") or "")
                if _missing and _missing != "conditions not fully aligned":
                    _detail_bits.append(f"missing={_missing}")
                _rows.append({
                    "Strategy": _sname,
                    "State":    _state_icon,
                    "Input":    _input_map.get(_in_h, _in_h),
                    "Execution": _exec_map.get(_ex_h, _ex_h),
                    "Last Exec": (f"{float(_last_exec_age):.1f}s" if _last_exec_age is not None else "—"),
                    "Action":   ("🟢 BUY" if _act == "BUY" else "🔴 SELL" if _act == "SELL" else "⚪ WAIT"),
                    "Bias":     _bias,
                    "Setup":    f"{_setup}%",
                    "Runtime":  f"{_runtime:.2f} ms",
                    "Rows":     f"{_rows_used}/{_rows_req}",
                    "Signal":   str(_d.get("signal", ""))[:60],
                    "Detail":   " | ".join(_detail_bits) if _detail_bits else "—",
                })
            _df_matrix = pd.DataFrame(_rows)
            st.dataframe(_df_matrix, hide_index=True, width='stretch')
            st.caption(
                "State now reflects per-strategy diagnostics from the scan cycle wrapper: "
                "ACTIVE_SIGNAL / WAITING / BLOCKED / ERROR. "
                "Input and Execution health are now shown as separate dimensions. "
                "Setup % is diagnostic-only and does not affect alert generation."
            )

        st.divider()

        # ── Alert Funnel ──────────────────────────────────────────────────
        st.markdown("### 🔻 Alert Funnel — this cycle")
        _n_total     = len(_se_matrix) if _se_matrix else _se_expected
        _n_executed  = len(_se_matrix)
        _n_developing = sum(1 for v in _se_matrix.values() if int(v.get("setup_progress", 0) or 0) >= 50)
        _n_near_setup = sum(1 for v in _se_matrix.values() if int(v.get("setup_progress", 0) or 0) >= 80)
        _n_error = sum(1 for v in _se_matrix.values() if str(v.get("status", "")).upper() == "ERROR")
        _n_blocked = sum(1 for v in _se_matrix.values() if str(v.get("status", "")).upper() == "BLOCKED")
        _buy_c       = _se.get("buy_count", 0)
        _sell_c      = _se.get("sell_count", 0)
        _n_candidate = max(_buy_c, _sell_c)
        _thr         = _se.get("alert_threshold", 3)
        _wthr        = _se.get("watch_threshold", max(1, _thr - 2))
        _n_watch_ok  = 1 if _n_candidate >= _wthr else 0
        _n_alert_ok  = 1 if _n_candidate >= _thr else 0

        f1, f2, f3, f4, f5, f6 = st.columns(6)
        f1.metric(f"{_n_total} Scheduled", "→")
        f2.metric("Executed", _n_executed)
        f3.metric("Developing (≥50%)", _n_developing)
        f4.metric("Near Setup (≥80%)", _n_near_setup)
        f5.metric(f"Watch/Alert (≥{_wthr}/≥{_thr})", f"{'✅' if _n_watch_ok else '—'} / {'✅' if _n_alert_ok else '—'}")
        f6.metric("Blocked / Error", f"{_n_blocked} / {_n_error}")

        _outcome = st.session_state.get("_latest_signal_outcome", {}) or {}
        if _outcome:
            _o_status = _outcome.get("status", "")
            _o_col = "🟢" if _o_status == "registered" else "🟡" if _o_status == "blocked" else "⚪"
            st.markdown(
                f"**Last registration attempt:** {_o_col} `{_o_status}` — "
                f"strategy `{_outcome.get('strategy','-')}`, action `{_outcome.get('action','-')}`"
                + (f", reason: _{_outcome.get('reason')}_" if _outcome.get("reason") else "")
            )

        # Recent rejections (existing gate-trace log, filtered to current symbol)
        _rej_log = list(reversed(getattr(api_helper, "_alert_rejection_log", [])))[:10]
        if _rej_log:
            with st.expander(f"🚫 Recent Rejections ({len(_rej_log)} shown)", expanded=False):
                for _rj in _rej_log:
                    st.markdown(
                        f"<div style='font-size:0.72rem;color:#8b949e;padding:2px 0'>"
                        f"<span style='color:#6e7681'>{_rj.get('time','')}</span> "
                        f"<b>{_rj.get('strategy','?')}</b> on <b>{_rj.get('contract','?')}</b> — "
                        f"<span style='color:#f59e0b'>{_rj.get('reason','?')}</span>"
                        f"</div>", unsafe_allow_html=True
                    )

        st.divider()

        # ── Detailed strategy inspector (only the selected one renders) ────
        st.markdown("### 🔍 Strategy Inspector")
        if _se_matrix:
            _insp_name = st.selectbox("Select a strategy to inspect", list(_se_matrix.keys()), key="_se_inspector_sel")
            _insp = _se_matrix.get(_insp_name, {})
            try:
                _hb_i = (strategies.get_strategy_heartbeat_snapshot() or {}).get(_insp_name, {})
            except Exception:
                _hb_i = {}
            _insp_live = dict(_insp)
            if _hb_i.get("last_started_ts"):
                _insp_live["last_started_ts"] = _hb_i.get("last_started_ts")
            if _hb_i.get("last_completed_ts"):
                _insp_live["last_completed_ts"] = _hb_i.get("last_completed_ts")
            _insp_dyn = strategies.get_current_execution_health(_insp_live, now=time.time())
            ic1, ic2 = st.columns([1, 1])
            with ic1:
                st.markdown(f"**{_insp_name}**")
                _insp_status = str(_insp.get("status", "WAITING")).upper()
                _insp_input_h = str(_insp.get("input_health", "MISSING")).upper()
                _insp_exec_h = str(_insp_dyn.get("execution_health", _insp.get("execution_health", "HEALTHY"))).upper()
                _insp_progress = int(_insp.get("setup_progress", 0) or 0)
                _insp_runtime = float(_insp.get("runtime_ms", 0) or 0)
                _insp_rows = _insp.get("rows_processed", "?")
                _insp_req = _insp.get("required_rows", "?")
                _insp_last_exec_age = _insp_dyn.get("last_completed_age_s")
                _insp_started_age = _insp_dyn.get("last_started_age_s")
                st.markdown(f"Action: **{_insp.get('action','?')}**")
                st.markdown(f"Signal: {_insp.get('signal','?')}")
                st.markdown(f"State: **{_insp_status}**")
                st.markdown(f"Input Health: **{_insp_input_h}**")
                st.markdown(f"Execution Health: **{_insp_exec_h}**")
                if _insp.get("input_reason"):
                    st.markdown(f"Input Reason: {_insp.get('input_reason')}")
                if _insp_dyn.get("execution_reason"):
                    st.markdown(f"Execution Reason: {_insp_dyn.get('execution_reason')}")
                if _insp_last_exec_age is not None:
                    st.markdown(f"Last Execution: **{float(_insp_last_exec_age):.1f}s ago**")
                if _insp_started_age is not None:
                    st.markdown(f"Last Start: **{float(_insp_started_age):.1f}s ago**")
                st.markdown(f"Direction Bias: **{_insp.get('direction_bias', 'NEUTRAL')}**")
                st.markdown(f"Setup Progress: **{_insp_progress}%**")
                if _insp.get("setup_note"):
                    st.markdown(f"Setup Note: {_insp.get('setup_note')}")
                st.markdown(f"Runtime: **{_insp_runtime:.2f} ms**")
                st.markdown(f"Rows Processed: **{_insp_rows}/{_insp_req}**")
                st.markdown(f"Data Age: **{_insp.get('data_age_min', 'n/a')} min**")
                if _insp.get("missing_conditions"):
                    st.markdown(f"Missing: {_insp.get('missing_conditions')}")
                if _insp.get("distance_to_signal"):
                    st.markdown(f"Distance to signal: {_insp.get('distance_to_signal')}")
                if _insp.get("error"):
                    st.error(f"{_insp.get('error')}")
            with ic2:
                _hide = {
                    "action", "signal", "status", "setup_progress", "runtime_ms", "rows_processed",
                    "required_rows", "data_age_min", "missing_conditions", "distance_to_signal",
                    "error", "direction_bias", "setup_note", "conditions",
                    "input_health", "input_reason", "execution_health", "execution_reason",
                    "last_execution_ts", "last_execution_age_s", "execution_gap_s",
                    "last_started_ts", "last_completed_ts", "last_started_age_s", "last_completed_age_s",
                    "completion_gap_s", "was_in_progress", "previous_start_age_s", "idle_since_last_completion_s"
                }
                _conds = _insp.get("conditions")
                if _conds:
                    st.markdown("**Conditions**")
                    st.json(_conds)
                _extra = {k: v for k, v in _insp.items() if k not in _hide}
                if _extra:
                    st.json(_extra)
                else:
                    st.caption("No condition-level breakdown published yet for this strategy "
                               "(Phase 2 instrumentation).")
        else:
            st.caption("No strategies to inspect this cycle.")

        # Recent engine exceptions (reuses the existing error ring buffer)
        if _ERR_RING:
            with st.expander(f"⚠️ Recent Exceptions ({len(_ERR_RING)})", expanded=False):
                for _err in list(reversed(_ERR_RING))[:15]:
                    st.markdown(
                        f"<div style='font-size:0.72rem;color:#8b949e;padding:2px 0'>"
                        f"<span style='color:#6e7681'>{_err.get('ts','')}</span> "
                        f"<b style='color:#f87171'>{_err.get('source','?')}</b> "
                        f"{_err.get('type','')}: {_err.get('msg','')}"
                        + (f" | {_err.get('extra','')}" if _err.get('extra') else "")
                        + f"</div>", unsafe_allow_html=True
                    )


if st.session_state.auto_pilot_active:
    if "auto_pilot_started" not in st.session_state:
        st.session_state.auto_pilot_started = False
    if not st.session_state.auto_pilot_started:
        st.session_state.auto_pilot_started = True
        # NOTE: st.stop() was removed. It caused WebSocket ambiguity:
        # st.stop() raises StopException → Streamlit sends websocket.close →
        # then the next st.rerun() tries to send → Uvicorn rejects with
        # "Unexpected ASGI message 'websocket.send', after sending 'websocket.close'"
        # Simply marking auto_pilot_started=True and letting the script continue
        # naturally to the sleep+rerun below is cleaner and avoids the race.

    # ── Guardian Action Queue — process every auto-pilot cycle ──────────────
    # Critical wiring: guardian bots run in background threads. Their EXIT
    # actions (EXIT_DECAY, EXIT_THESIS, AUTHORITY_EXIT_EXECUTED, TRAIL_SL)
    # must be processed on every render cycle — not just when the user is
    # viewing the Live Control tab.
    if GUARDIAN_AVAILABLE:
        try:
            _gm_ap = get_or_create_manager()   # always the module singleton
            st.session_state.guardian_manager = _gm_ap   # keep session_state in sync
            # Ensure open_live_alerts exists before iterating
            if "open_live_alerts" not in st.session_state:
                st.session_state.open_live_alerts = {}
            for _ga in (_gm_ap.get_pending_actions() if _gm_ap else []):
                _contract = _ga.contract
                if _contract in st.session_state.open_live_alerts:
                    _as = st.session_state.open_live_alerts[_contract]
                    if _ga.action == "PRICE_STALE":
                        _as["Price Source"]    = _ga.reason[:40]
                        _as["Guardian Action"] = "PRICE_STALE"
                    elif _ga.action == "TRAIL_SL" and _ga.new_sl:
                        _cur_sl = _safe_float(_as.get("Current Stop Loss", 0))
                        if _ga.new_sl > _cur_sl:
                            _apply_effective_sl_state(
                                _as,
                                _contract,
                                source="GUARDIAN_FRAGMENT",
                                guardian_dynamic_sl=_ga.new_sl,
                            )
                            _as["Action Notes"] = f"Guardian trailed SL → ₹{_ga.new_sl:.2f}"
                            try:
                                api_helper.save_alert_full_state(_as)
                            except Exception:
                                pass
                    elif _ga.action == "TRAIL_TARGET":
                        if _ga.new_target:
                            _as["Current Target"] = _ga.new_target
                        if _ga.new_sl:
                            _cur_sl = _safe_float(_as.get("Current Stop Loss", 0))
                            if _ga.new_sl > _cur_sl:
                                _apply_effective_sl_state(
                                    _as,
                                    _contract,
                                    source="GUARDIAN_TARGET_FRAGMENT",
                                    guardian_dynamic_sl=_ga.new_sl,
                                )
                        _as["Action Notes"] = _ga.reason[:140]
                        try:
                            api_helper.save_alert_full_state(_as)
                        except Exception:
                            pass
                    elif _ga.action == "AUTHORITY_EXIT_EXECUTED":
                        # v79 FIX: route through _close_live_alert() — see the
                        # matching fix + full explanation at the other drain
                        # point above. Same bug, same fix, two call sites.
                        _as["Status"]  = "CLOSED"
                        _as["Guardian Action"] = "AUTHORITY_EXIT_EXECUTED"
                        _as["Guardian Reason"] = _ga.reason
                        _as["Exit Reason"]     = f"⚡ Authority Exit: {_ga.reason}"
                        _as["Current Price"]   = _ga.live_price
                        try:
                            _close_live_alert(_contract, _as, _as["Exit Reason"])
                        except Exception as _cle2:
                            _log(f"[Guardian] _close_live_alert failed after Authority exit for {_contract}: {_cle2}")
                        continue
                    elif _ga.action in ("EXIT_PROFIT","EXIT_EVEN","EXIT_LOSS","EXIT_THESIS","EXIT_DECAY"):
                        _as["Guardian Action"] = _ga.action
                        _as["Guardian Reason"] = _ga.reason
                        _as["Guardian Urgency"] = _ga.urgency
                    if getattr(_ga, "health_degraded", False):
                        _as["Action Notes"] = f"⚠️ HEALTH ENGINE DEGRADED — {_as.get('Action Notes', '')}"
                        _log(f"[HealthDegraded] contract={_contract} action={_ga.action} "
                             f"survival={_ga.survival:.1f} — fallback values used this cycle")
                    _as["Last Guardian Check"] = _ga.timestamp.strftime("%H:%M:%S")
                    st.session_state.open_live_alerts[_contract] = _as
        except Exception:
            pass

    try:
        if "last_auto_refresh" not in st.session_state:
            st.session_state.last_auto_refresh = datetime.now() - timedelta(seconds=240)

        # Smart candle-close check for spot data.
        # Only fetch Nifty 50 when a new candle has closed — not on a fixed timer.
        # 5-minute candles: maximum ~12 fetches/hour vs 1800 previously.
        #
        # v83 FIX: added a Guardian-aware gate, per explicit request. While any
        # Guardian Bot is actively monitoring an open position, this block now
        # skips the historical-candle fetch entirely — only the lightweight
        # ATM/LTP path (market_cache, already running independently) keeps
        # updating. Rationale: while a position is open, the priority is
        # protecting that position with the freshest possible price, not
        # re-pulling a multi-day historical candle file every 60s for fresh
        # ENTRY signals — Guardian's own exit logic already reads live price
        # directly (api_helper.get_live_price → WebSocket cache), completely
        # independent of this historical fetch. Once Guardian goes back to
        # idle (no open positions), normal historical refresh resumes so the
        # scanner has fresh data to find the next entry.
        _guardian_busy = False
        try:
            _gm_busy_chk = (st.session_state.get("guardian_manager") or
                            (get_or_create_manager() if GUARDIAN_AVAILABLE else None))
            _guardian_busy = bool(_gm_busy_chk and _gm_busy_chk.active_count > 0)
        except Exception:
            pass

        if (datetime.now() - st.session_state.last_auto_refresh).total_seconds() >= 60:
            # v89 FIX: this block used to skip entirely while Guardian was busy.
            # But the only thing it does is refresh the single NIFTY 50 spot
            # candle (already throttled below by _spot_needs to ~12 calls/hour)
            # — there's no per-option-strike backfill here to protect against.
            # That spot_df is what feeds the ENTIRE Live Strategy Matrix and the
            # macro [Signal] Threshold override mechanism. Skipping it for the
            # full duration of every open position (i.e. most of the trading
            # day) meant every strategy panel AND the override signal itself
            # were evaluating 30-40+ minute-old candles. Always keep this cheap
            # refresh running; only the heavier, genuinely expensive option-
            # strike historical backfills (handled elsewhere) should be gated
            # behind Guardian-busy.
            if _guardian_busy:
                _log("[AutoRefresh] Guardian busy — option-strike backfills "
                     "paused, but spot index candle refresh still runs "
                     "(cheap, single-symbol, throttled to candle-close only).")
            # v96 FIX: This used to duplicate ensure_cache_loaded()'s own
            # staleness check (age > interval+15s) and then call
            # fetch_and_save_historical_data() directly on a SEPARATE code
            # path — two independent pipelines computing the same throttle
            # logic, which is what caused the [History] log spam / AB1021
            # rate-limit errors traced on 2026-06-30. v95 then "fixed" this
            # by blocking BOTH pipelines entirely, which broke the only
            # mechanism feeding fresh candles to strategy indicators
            # (MACD/EMA/ADX never crossed because the DataFrame froze —
            # see api_helper.ensure_cache_loaded() docstring for the full
            # writeup). Correct fix: collapse to ONE call through the
            # already-throttled ensure_cache_loaded() — same staleness gate,
            # single source of truth, no duplicate API calls.
            fetch_days = 10 if selected_timeframe in ("1m","3m","5m") else 20
            api_helper.ensure_cache_loaded(user_input, timeframe_key=selected_timeframe, days=fetch_days)
            try:
                fetch_and_update_tickers()
            except Exception:
                pass
            st.session_state.last_auto_refresh = datetime.now()
    except Exception:
        pass

    # ── Smart Rerun — only trigger when data has meaningfully changed ────────
    # Problem: st.rerun() every 2 seconds was freezing the UI because each rerun
    # made API calls (now moved to market_cache.py background thread).
    # Better approach: check if anything actually changed since last rerun.
    # If not, skip the rerun entirely — UI stays interactive, no flicker.
    try:
        _publish_mobile_status()
    except Exception as _mobile_publish_exc:
        _log(f"[MobileStatus] publish failed: {_mobile_publish_exc}")

    _ist       = timezone(timedelta(hours=5, minutes=30))
    _now_ist   = datetime.now(_ist)
    _in_market = (_now_ist.weekday() < 5 and
                  (_now_ist.hour > 9 or (_now_ist.hour == 9 and _now_ist.minute >= 15)) and
                  (_now_ist.hour < 15 or (_now_ist.hour == 15 and _now_ist.minute <= 30)))

    _user_interacting = any(
        st.session_state.get(f"guardian_panel_open_{k}", False)
        for k in st.session_state.get("open_live_alerts", {})
    )
    _paused = st.session_state.get("_auto_refresh_paused", False)

    if _paused:
        time.sleep(10)
    elif _user_interacting:
        time.sleep(7)
    else:
        # Keep cycle latency low so heartbeat-triggered scans run close to schedule.
        if st.session_state.get("auto_pilot_active", False) and _in_market:
            time.sleep(0.4)
        else:
            time.sleep(2 if _in_market else 15)

    # ── 3:15 PM Force-Exit — close ALL positions before expiry ─────────────
    # NSE stops F&O trading at 3:30 PM. We exit at 3:15 to get better fills.
    # This runs every auto-pilot cycle, so it will fire within 6s of 3:15.
    if api_helper.is_force_exit_time():
        _open_now = dict(st.session_state.get("open_live_alerts", {}))
        for _fe_contract, _fe_alert in list(_open_now.items()):
            _log(f"[ForceExit] 3:15 PM — force-closing {_fe_contract}")
            _close_live_alert(
                _fe_contract, _fe_alert,
                reason="⏰ 3:15 PM FORCE EXIT — market closes at 3:30 PM",
                cooldown_minutes=_configured_reentry_cooldown_mins()
            )
            api_helper.delete_open_live_alert(_fe_contract)
        if _open_now:
            _log(f"[ForceExit] Closed {len(_open_now)} position(s) at 3:15 PM")

    # ── Smart change detection ──────────────────────────────────────────────
    # Stay on the current full-app run unless a real trade/safety event requires
    # structural main-script work.
    _should_rerun = False

    try:
        _last_cache_count = st.session_state.get("_last_mc_count", 0)
        _cur_cache_count  = _MC.get("refresh_count") if _MC else 0
        _cache_is_new     = _cur_cache_count > _last_cache_count

        # Check for pending Guardian actions (MUST rerun to process)
        _gm_sr = (st.session_state.get("guardian_manager") or
                  (get_or_create_manager() if GUARDIAN_AVAILABLE else None))
        _has_guardian_actions = (_gm_sr and
                                  hasattr(_gm_sr, "_action_queue") and
                                  not _gm_sr._action_queue.empty()
                                  if _gm_sr else False)

        # NOTE: Price-change reruns are NO LONGER NEEDED here.
        # @st.fragment(run_every=2/3) handles all display updates for tickers
        # and ATM radar independently. Full-page reruns are now reserved for
        # actual trade events (Guardian actions, new alerts) only.
        _price_changed = False   # Fragment handles price display — no full rerun

        # ── MINIMAL RERUN POLICY ─────────────────────────────────────────────
        # Core principle: full-page reruns cause the grey screen + collapsed expanders.
        # The market cache already updates prices in the background (zero UI impact).
        # Therefore: ONLY rerun when there are trade actions to process.
        # Price display updates happen automatically on the NEXT rerun that IS triggered.
        #
        # When to rerun (trade events only):
        #   - Guardian has a pending action (SL hit, exit recommendation)
        #   - Cache is completely stuck (safety net only)
        # When NOT to rerun:
        #   - Price moved 0.5% (cache has it, no rerender needed)
        #   - New cache refresh cycle (cache works in background)
        #   - Regular timer ticks (ATM display updates on next trade-event rerun)

        _mc_age_secs  = ((datetime.now() - _MC.get("last_update")).total_seconds()
                         if _MC and _MC.get("last_update") else 999)
        _cache_frozen = _mc_age_secs > 60   # Only safety-net: frozen > 60s (was 15s)

        # Check for pending signal from the ATM fragment
        _fragment_signal = st.session_state.pop("_fragment_pending_signal", None)
        if _fragment_signal:
            # Fragment detected a confirmed BUY signal → register it in main flow
            # (Fragment can't call _register_live_alert directly — needs main context)
            try:
                _frag_contract = _fragment_signal.get("contract", "")
                if not _frag_contract:
                    _feature_log("fragment_promote", "dropped", "missing contract", strategy=str(_fragment_signal.get("strategy", "")))
                    _log(f"[FragmentPromote] dropped missing contract | {_signal_audit_summary(_fragment_signal)}")
                elif api_helper.is_contract_open_today(_frag_contract):
                    _FRAGMENT_AUDIT_STATE["last_promote_ts"] = datetime.now().strftime("%H:%M:%S")
                    _FRAGMENT_AUDIT_STATE["last_contract"] = _frag_contract
                    _FRAGMENT_AUDIT_STATE["last_strategy"] = str(_fragment_signal.get("strategy", ""))
                    _FRAGMENT_AUDIT_STATE["last_action"] = str(_fragment_signal.get("action", ""))
                    _FRAGMENT_AUDIT_STATE["last_status"] = "skipped_open"
                    _FRAGMENT_AUDIT_STATE["last_reason"] = "contract already open today"
                    _FRAGMENT_AUDIT_STATE["last_detail"] = _signal_audit_summary(_fragment_signal)
                    _feature_log("fragment_promote", "skipped_open", _signal_audit_summary(_fragment_signal), contract=_frag_contract, strategy=str(_fragment_signal.get("strategy", "")))
                    _log(f"[FragmentPromote] skipped already-open contract={_frag_contract} | {_signal_audit_summary(_fragment_signal)}")
                else:
                    _FRAGMENT_AUDIT_STATE["last_promote_ts"] = datetime.now().strftime("%H:%M:%S")
                    _FRAGMENT_AUDIT_STATE["last_contract"] = _frag_contract
                    _FRAGMENT_AUDIT_STATE["last_strategy"] = str(_fragment_signal.get("strategy", ""))
                    _FRAGMENT_AUDIT_STATE["last_action"] = str(_fragment_signal.get("action", ""))
                    _FRAGMENT_AUDIT_STATE["last_status"] = "promoted"
                    _FRAGMENT_AUDIT_STATE["last_reason"] = ""
                    _FRAGMENT_AUDIT_STATE["last_detail"] = _signal_audit_summary(_fragment_signal)
                    _feature_log("fragment_promote", "promoted", _signal_audit_summary(_fragment_signal), contract=_frag_contract, strategy=str(_fragment_signal.get("strategy", "")))
                    _log(f"[FragmentPromote] pending -> auto_register | {_signal_audit_summary(_fragment_signal)}")
                    st.session_state["_auto_register_signal"] = _fragment_signal
            except Exception:
                pass

        _should_rerun = (
            _has_guardian_actions  or   # Guardian has SL hit / exit action → MUST process
            bool(st.session_state.get("_auto_register_signal")) or  # Fragment flagged a trade
            _cache_frozen          or   # Cache completely dead → safety rerun
            _cur_cache_count == 0       # Cache not yet started
        )

        # ── Near-threshold: keep strategy engine live every 8s ────────────────
        # If WATCH BUY shows 1-2 signals (near threshold of 3), the page MUST
        # keep rerendering so the strategy engine can detect when it crosses.
        # Without this: page rendered once at 10:05, signal fired at 10:12,
        # page never rerenders → missed. V20-V30 used full rerenders constantly;
        # minimal rerun policy broke this. Now: 8s rerun only near threshold.
        # Drop fragment-era rerun flags from older sessions/builds.
        st.session_state.pop("_near_threshold_trigger", None)
        st.session_state.pop("_engine_heartbeat_trigger", None)

        # Outside market hours: slow rerun every 60 seconds (just to keep session alive)
        if not _in_market:
            _cache_age_outside = _cur_cache_count - st.session_state.get("_last_mc_count", 0)
            _should_rerun = _should_rerun or _cache_age_outside > 30
        st.session_state["_last_mc_count"] = _cur_cache_count
    except Exception as _main_rerun_exc:
        _should_rerun = False
        try:
            _controller_sig = (
                f"{type(_main_rerun_exc).__name__}:{str(_main_rerun_exc)[:160]}"
            )
            st.session_state["_main_rerun_controller_error_sig"] = _controller_sig
            st.session_state["_main_rerun_controller_error_ts"] = time.time()
            st.session_state["_main_rerun_controller_error_count"] = int(
                st.session_state.get("_main_rerun_controller_error_count", 0) or 0
            ) + 1
            _log_exc("MainRerunController", _main_rerun_exc, _controller_sig)
        except Exception:
            pass

    if _should_rerun:
        _safe_rerun(min_gap=1.8, channel="engine_heartbeat")

# Legacy unconditional rerun loop removed.
# Full-page reruns are now event-driven via _should_rerun + fragment heartbeat.
