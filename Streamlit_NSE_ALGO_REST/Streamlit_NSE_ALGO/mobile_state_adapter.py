from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

import api_helper
from runtime_paths import (
    API_LOG_PATH,
    CONTROL_REQUESTS_PATH,
    DB_PATH,
    MOBILE_STATUS_PATH,
    RUNTIME_STATE_PATH,
)


def _safe_float(value, default: float = 0.0) -> float:
    try:
        if value in (None, "", "—"):
            return default
        if isinstance(value, str):
            value = value.replace("₹", "").replace(",", "").replace("%", "").replace("+", "").strip()
        return float(value)
    except Exception:
        return default


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _read_only_conn() -> sqlite3.Connection:
    uri = f"file:{DB_PATH.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=3)
    try:
        conn.execute("PRAGMA busy_timeout=3000")
    except Exception:
        pass
    return conn


def _query_all(sql: str, params: tuple = ()) -> list[tuple]:
    if not DB_PATH.exists():
        return []
    try:
        conn = _read_only_conn()
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def _query_one(sql: str, params: tuple = (), default=None):
    rows = _query_all(sql, params)
    return rows[0] if rows else default


def _status_snapshot() -> dict:
    data = _read_json(MOBILE_STATUS_PATH, {})
    return data if isinstance(data, dict) else {}


def _runtime_state() -> dict:
    data = _read_json(RUNTIME_STATE_PATH, {})
    return data if isinstance(data, dict) else {}


def _control_requests() -> list[dict]:
    data = _read_json(CONTROL_REQUESTS_PATH, [])
    return data if isinstance(data, list) else []


def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def get_mobile_market_snapshot() -> dict:
    snap = _status_snapshot()
    live = snap.get("live", {}) or {}
    return {
        "spot_price": _safe_float(live.get("spot_price")),
        "spot_source": str(live.get("spot_source", "UNKNOWN") or "UNKNOWN"),
        "spot_age_seconds": live.get("spot_age_seconds"),
        "atm_strike": live.get("atm_strike", 0),
        "expiry": str(live.get("expiry", "") or ""),
        "ce_symbol": str(live.get("ce_symbol", "") or ""),
        "ce_ltp": _safe_float(live.get("ce_ltp")),
        "ce_source": str(live.get("ce_source", "UNKNOWN") or "UNKNOWN"),
        "ce_age_seconds": live.get("ce_age_seconds"),
        "pe_symbol": str(live.get("pe_symbol", "") or ""),
        "pe_ltp": _safe_float(live.get("pe_ltp")),
        "pe_source": str(live.get("pe_source", "UNKNOWN") or "UNKNOWN"),
        "pe_age_seconds": live.get("pe_age_seconds"),
        "market_open": bool(live.get("market_open", False)),
        "market_phase": str(live.get("market_phase", "CLOSED") or "CLOSED"),
        "last_market_update": live.get("last_market_update"),
        "cache_age_seconds": live.get("cache_age_seconds"),
        "refresh_latency_ms": live.get("refresh_latency_ms"),
    }


def get_mobile_strategy_health_summary() -> dict:
    snap = _status_snapshot()
    strategy = snap.get("strategy", {}) or {}
    return {
        "total": int(strategy.get("total", 13) or 13),
        "healthy": int(strategy.get("healthy", 0) or 0),
        "slow": int(strategy.get("slow", 0) or 0),
        "stuck": int(strategy.get("stuck", 0) or 0),
        "blocked": int(strategy.get("blocked", 0) or 0),
        "error": int(strategy.get("error", 0) or 0),
        "cycle_age_seconds": strategy.get("cycle_age_seconds"),
        "cycle_runtime_ms": strategy.get("cycle_runtime_ms"),
        "cycle_count": strategy.get("cycle_count"),
        "engine_error": str(strategy.get("engine_error", "") or ""),
        "items": list(strategy.get("items", []) or []),
    }


def get_mobile_active_alerts() -> list[dict]:
    snap = _status_snapshot()
    active = list((snap.get("alerts", {}) or {}).get("active", []) or [])
    if active:
        return active

    rows = _query_all(
        """
        SELECT contract, strategy, signal, entry, stop_loss, target, current_price, status, last_update, summary
        FROM open_live_alerts
        WHERE status NOT IN ('CLOSED', 'EXPIRED', 'EXIT')
        ORDER BY last_update DESC
        """
    )
    return [
        {
            "contract": row[0],
            "trade_id": row[0],
            "alert_id": row[0],
            "option_type": "CE" if str(row[0]).endswith("CE") else "PE" if str(row[0]).endswith("PE") else "",
            "strategy": row[1],
            "direction": row[2],
            "entry_price": _safe_float(row[3]),
            "stop_loss": _safe_float(row[4]),
            "trail_stop_loss": _safe_float(row[4]),
            "manual_sl": 0.0,
            "guardian_dynamic_sl": _safe_float(row[4]),
            "authority_protection_sl": 0.0,
            "effective_sl": _safe_float(row[4]),
            "target": _safe_float(row[5]),
            "current_target": _safe_float(row[5]),
            "current_price": _safe_float(row[6]),
            "status": row[7],
            "last_update": row[8],
            "summary": row[9],
            "guardian_state": "UNKNOWN",
        }
        for row in rows
    ]


def get_mobile_alert_history(limit: int = 25) -> list[dict]:
    rows = _query_all(
        """
        SELECT contract, strategy, status, entry_price, exit_price, profit_inr, profit_pct,
               entry_time, exit_time, exit_reason, lots, lot_size
        FROM trade_history
        WHERE trade_date = ?
        ORDER BY id DESC
        LIMIT ?
        """,
        (_today_str(), limit),
    )
    history = []
    for row in rows:
        metrics = api_helper.normalize_trade_metrics(
            {
                "entry_price": row[3],
                "exit_price": row[4],
                "profit_inr": row[5],
                "profit_pct": row[6],
                "lots": row[10],
                "lot_size": row[11],
            }
        )
        history.append(
            {
                "contract": row[0],
                "strategy": row[1],
                "status": row[2],
                "entry": _safe_float(row[3]),
                "entry_price": _safe_float(row[3]),
                "exit": _safe_float(row[4]),
                "exit_price": _safe_float(row[4]),
                "pnl_inr": _safe_float(row[5]),
                "pnl_pct": _safe_float(row[6]),
                "premium_move_pct": _safe_float(row[6]),
                "roi_pct": _safe_float(metrics.get("roi_pct"), 0.0),
                "invested_amount": _safe_float(metrics.get("invested_amount"), 0.0),
                "quantity": int(metrics.get("quantity") or 0),
                "lot_count": int(row[10] or 0),
                "lot_size": int(row[11] or 0),
                "entry_time": row[7],
                "exit_time": row[8],
                "exit_reason": row[9] or "",
            }
        )
    return history


def get_mobile_guardian_state() -> dict:
    snap = _status_snapshot()
    guardian = snap.get("guardian", {}) or {}
    return {
        "status": str(guardian.get("status", "UNKNOWN") or "UNKNOWN"),
        "active_count": int(guardian.get("active_count", 0) or 0),
        "watchdog_running": bool(guardian.get("watchdog_running", False)),
        "watchdog_restarts": int(guardian.get("watchdog_restarts", 0) or 0),
        "cycle_age_seconds": guardian.get("cycle_age_seconds"),
        "items": list(guardian.get("items", []) or []),
    }


def get_mobile_pnl_summary() -> dict:
    snap = _status_snapshot()
    pnl = snap.get("pnl", {}) or {}
    if pnl:
        return pnl

    active_alerts = get_mobile_active_alerts()
    unrealized = sum(_safe_float(item.get("current_pnl_inr")) for item in active_alerts)
    stats = _query_one(
        """
        SELECT
            COALESCE(SUM(profit_inr), 0),
            COUNT(*),
            SUM(CASE WHEN profit_inr > 0 THEN 1 ELSE 0 END),
            SUM(CASE WHEN profit_inr < 0 THEN 1 ELSE 0 END)
        FROM trade_history
        WHERE trade_date = ?
        """,
        (_today_str(),),
        default=(0, 0, 0, 0),
    )
    realized = _safe_float(stats[0] if stats else 0)
    trade_count = int((stats[1] if stats else 0) or 0)
    wins = int((stats[2] if stats else 0) or 0)
    losses = int((stats[3] if stats else 0) or 0)
    return {
        "realized_inr": realized,
        "unrealized_inr": unrealized,
        "total_inr": realized + unrealized,
        "trade_count": trade_count,
        "wins": wins,
        "losses": losses,
        "win_rate": round((wins / trade_count) * 100, 1) if trade_count else None,
        "active_positions": len(active_alerts),
        "history": get_mobile_alert_history(),
    }


def get_mobile_system_health() -> dict:
    snap = _status_snapshot()
    return {
        "status": dict(snap.get("status", {}) or {}),
        "system_health": dict(snap.get("system_health", {}) or {}),
        "authority": dict(snap.get("authority", {}) or {}),
        "generated_at": snap.get("generated_at"),
    }


def get_mobile_runtime_status() -> dict:
    snap = _status_snapshot()
    desktop = snap.get("desktop", {}) or {}
    return {
        "generated_at": snap.get("generated_at"),
        "application_version": desktop.get("application_version", "V96d"),
        "strategy_engine_version": desktop.get("strategy_engine_version", "2C.1"),
        "desktop_build_version": desktop.get("desktop_build_version", "1.0.0"),
        "build_date": desktop.get("build_date"),
        "build_info": dict(desktop.get("build_info", {}) or {}),
        "runtime_state": dict(desktop.get("runtime_state", {}) or _runtime_state()),
        "mobile_status_path": str(MOBILE_STATUS_PATH),
        "db_path": str(DB_PATH),
    }


def get_mobile_live_status() -> dict:
    market = get_mobile_market_snapshot()
    strategy = get_mobile_strategy_health_summary()
    guardian = get_mobile_guardian_state()
    pnl = get_mobile_pnl_summary()
    authority = dict((_status_snapshot().get("authority", {}) or {}))
    status_block = (_status_snapshot().get("status", {}) or {})
    return {
        "market": market,
        "status": {
            "broker": status_block.get("broker", "UNKNOWN"),
            "broker_message": status_block.get("broker_message", ""),
            "websocket": status_block.get("websocket", "UNKNOWN"),
            "market_data": status_block.get("market_data", "UNKNOWN"),
            "circuit_breaker": status_block.get("circuit_breaker", "UNKNOWN"),
            "guardian": status_block.get("guardian", guardian.get("status", "UNKNOWN")),
            "alerts_paused": bool(status_block.get("alerts_paused", False)),
            "manual_alert_pause": bool(status_block.get("manual_alert_pause", False)),
            "active_alert_count": int(status_block.get("active_alert_count", len(get_mobile_active_alerts())) or 0),
        },
        "strategy": strategy,
        "guardian": guardian,
        "pnl": pnl,
        "authority": authority,
    }


def get_mobile_control_status(limit: int = 20) -> dict:
    requests = list(reversed(_control_requests()[-limit:]))
    return {
        "pending_count": sum(1 for item in requests if str(item.get("status", "")).upper() in {"QUEUED", "RUNNING", "PENDING", "PROCESSING"}),
        "requests": requests,
    }


def get_recent_api_log_lines(limit: int = 40) -> list[str]:
    if not API_LOG_PATH.exists():
        return []
    try:
        lines = API_LOG_PATH.read_text(encoding="utf-8", errors="ignore").splitlines()
        return lines[-limit:]
    except Exception:
        return []
