"""
api_helper.py - Angel One SmartAPI Integration

FIXES applied (v4):
  - PROXY KILL: clears all Windows system/env proxy settings before requests loads
  - requests.Session monkey-patched so trust_env=False on EVERY session globally
  - trust_env=False set on SmartConnect's internal requests.Session
  - generateToken(refreshToken) called after login [CRITICAL]
  - getMarketData called with correct signature: (mode, {exch: [tokens]})
  - _CONNECTION_STATUS dict exposes every login step to the UI
  - Chunked historical fetch to respect Angel One per-request limits
"""

import os
import sys

# ══════════════════════════════════════════════════════════════════════════════
# PROXY KILL — runs before requests / SmartApi are imported
# ══════════════════════════════════════════════════════════════════════════════
# Root cause: Windows has a dead proxy at 127.0.0.1:9 in IE/registry settings.
# requests.Session(trust_env=True) reads this via urllib3's system-proxy lookup,
# causing ProxyError / WinError 10061 on every Angel One HTTPS call.
# Three-layer kill:
#   1. Clear env vars so urllib3 never finds HTTP_PROXY
#   2. Set NO_PROXY=* so urllib3 bypasses proxy for all hosts
#   3. Monkey-patch requests.Session.__init__ so every session ever created
#      (including SmartConnect's internal one) has trust_env=False permanently
for _pk in ("HTTP_PROXY","HTTPS_PROXY","http_proxy","https_proxy",
            "ALL_PROXY","all_proxy","REQUESTS_CA_BUNDLE"):
    os.environ.pop(_pk, None)
os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"

# Monkey-patch BEFORE SmartApi/requests are imported
import requests as _requests_mod

_orig_session_init = _requests_mod.Session.__init__

def _no_proxy_session_init(self, *args, **kwargs):
    _orig_session_init(self, *args, **kwargs)
    self.trust_env = False                          # never read registry/env proxy
    self.proxies   = {"http": "", "https": ""}     # explicit empty proxy list

_requests_mod.Session.__init__ = _no_proxy_session_init

# Also patch request() to raise the default connect timeout from 7s to 30s.
# SmartConnect's internal session uses a 7s timeout, which causes ConnectTimeoutError
# on slow responses. We intercept and raise it only if the caller left timeout at 7.
_orig_session_request = _requests_mod.Session.request

def _longer_timeout_request(self, method, url, **kwargs):
    if kwargs.get("timeout") in (None, 7, (7, 7)):
        kwargs["timeout"] = (30, 60)   # (connect_timeout, read_timeout) in seconds
    return _orig_session_request(self, method, url, **kwargs)

_requests_mod.Session.request = _longer_timeout_request

# ── Suppress SmartAPI ipify.org DNS noise ────────────────────────────────────
# SmartConnect calls api.ipify.org at startup to get the public IP for headers.
# On restricted networks (corporate firewalls, VPNs), this DNS lookup fails and
# produces a LOUD error log — even though SmartAPI already falls back to 127.0.0.1.
# Suppress the specific logger that generates it.
try:
    import logging as _sm_logging
    _sm_logging.getLogger("SmartApi.smartConnect").setLevel(_sm_logging.CRITICAL)
    _sm_logging.getLogger("SmartApi").setLevel(_sm_logging.CRITICAL)
except Exception:
    pass
print("[api_helper] requests.Session patched - proxy disabled, timeout raised to 30s")

import json
import time
import random
import re
import threading
import unicodedata
import collections
import itertools
import math
import queue
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, date

import numpy as np
import pandas as pd
import requests
from dotenv import load_dotenv

from desktop_logging import configure_logging, get_logger
from desktop_runtime import alerts_paused, request_shutdown, shutdown_requested
from desktop_security import (
    clear_broker_credentials as clear_secure_broker_credentials,
    load_broker_credentials,
    save_broker_credentials as save_secure_broker_credentials,
)
from runtime_paths import DB_PATH, NFO_TOKEN_MAP_FILE as RUNTIME_NFO_TOKEN_MAP_FILE
from runtime_paths import SOURCE_ROOT, TOKEN_MAP_FILE as RUNTIME_TOKEN_MAP_FILE, ensure_runtime_dirs

configure_logging()
_API_LOGGER = get_logger("api")
_ERROR_LOGGER = get_logger("error")

# ── Credentials ───────────────────────────────────────────────────────────────
_env_candidates = [
    os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"),
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"),
    os.path.join(os.getcwd(), ".env"),
]
_env_seen = set()
if not getattr(sys, "frozen", False):
    for _env_path in _env_candidates:
        _norm = os.path.normpath(_env_path)
        if _norm in _env_seen:
            continue
        _env_seen.add(_norm)
        if os.path.exists(_norm):
            load_dotenv(_norm, override=True)


def _clean_env(val: str) -> str:
    """Strip whitespace and accidental quotes from env values."""
    if not val:
        return ""
    val = val.strip()
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        val = val[1:-1].strip()
    return val


def mask_secret(value: str, *, visible_prefix: int = 4, placeholder: str = "(not set)") -> str:
    text = str(value or "").strip()
    if not text:
        return placeholder
    prefix = text[: max(0, visible_prefix)]
    return f"{prefix}****" if prefix else "****"


def _load_runtime_credentials() -> tuple[dict[str, str], str]:
    try:
        secure_creds = load_broker_credentials()
        if all(secure_creds.get(k) for k in ("API_KEY", "CLIENT_ID", "PIN", "TOTP_SECRET")):
            return secure_creds, "dpapi"
    except Exception as _cred_exc:
        _ERROR_LOGGER.error("Failed to load secure broker credentials: %s", _cred_exc)

    env_creds = {
        "API_KEY": _clean_env(os.getenv("API_KEY", "")),
        "CLIENT_ID": _clean_env(os.getenv("CLIENT_ID", "")),
        "PIN": _clean_env(os.getenv("PIN", "")),
        "TOTP_SECRET": _clean_env(os.getenv("TOTP_SECRET", "")),
    }
    if all(env_creds.values()):
        return env_creds, "environment"
    if not getattr(sys, "frozen", False):
        return env_creds, "development"
    return env_creds, "missing"


_RUNTIME_CREDS, _CREDENTIAL_SOURCE = _load_runtime_credentials()
API_KEY = _RUNTIME_CREDS.get("API_KEY", "")
CLIENT_ID = _RUNTIME_CREDS.get("CLIENT_ID", "")
PIN = _RUNTIME_CREDS.get("PIN", "")
TOTP_SECRET = _RUNTIME_CREDS.get("TOTP_SECRET", "")


def refresh_runtime_credentials() -> dict[str, str]:
    global API_KEY, CLIENT_ID, PIN, TOTP_SECRET, _CREDENTIAL_SOURCE
    runtime_creds, _CREDENTIAL_SOURCE = _load_runtime_credentials()
    API_KEY = runtime_creds.get("API_KEY", "")
    CLIENT_ID = runtime_creds.get("CLIENT_ID", "")
    PIN = runtime_creds.get("PIN", "")
    TOTP_SECRET = runtime_creds.get("TOTP_SECRET", "")
    _CONNECTION_STATUS["client_id"] = mask_secret(CLIENT_ID)
    _CONNECTION_STATUS["api_key"] = mask_secret(API_KEY)
    _CONNECTION_STATUS["credential_mode"] = _CREDENTIAL_SOURCE
    return runtime_creds

# ── Connection status (visible to UI) ─────────────────────────────────────────
_CONNECTION_STATUS = {
    "state":        "disconnected",   # disconnected | connecting | connected | failed
    "message":      "Not connected",
    "last_attempt": None,
    "login_time":   None,
    "client_id":    mask_secret(CLIENT_ID),
    "api_key":      mask_secret(API_KEY),
    "error":        None,
    "packages_ok":  False,
    "credential_mode": _CREDENTIAL_SOURCE,
    "auth_state": "NOT_STARTED",
    "session_generation": 0,
    "login_count": 0,
    "login_timestamp": None,
    "last_auth_success": None,
    "last_auth_failure": None,
    "last_reauth_reason": None,
    "login_in_progress": False,
    "reauth_in_progress": False,
    "client_available": False,
    "jwt_available": False,
    "refresh_token_available": False,
    "feed_token_available": False,
    "rest_state": "IDLE",
    "rest_message": "REST idle",
    "rest_last_error": None,
    "rest_circuit_open": False,
    "rest_retry_after": None,
    "rest_last_endpoint": None,
    "history_state": "IDLE",
    "history_message": "History idle",
    "history_last_error": None,
    "history_recovery_in_progress": False,
    "history_recovery_paused_until": None,
    "startup_phase": "IDLE",
    "startup_in_progress": False,
}

_REST_STATUS_LOCK = threading.Lock()
_HISTORY_REQUEST_LOCK = threading.Lock()
_STARTUP_WARMUP_LOCK = threading.Lock()
_STARTUP_WARMUP_QUEUE = queue.PriorityQueue()
_STARTUP_WARMUP_TASKS = {}
_STARTUP_WARMUP_WORKER = None
_STARTUP_WARMUP_SEQ = itertools.count()
_STARTUP_WARMUP_MAX_CONCURRENCY = 0
_STARTUP_WARMUP_ACTIVE = 0
_STARTUP_WARMUP_ROWS_REQUIRED = 100
_STARTUP_WARMUP_ROWS_BUFFER = 20
_HISTORY_REST_CATEGORY = "HISTORY_REST"


def _iso_or_none(value) -> str | None:
    if value is None:
        return None
    try:
        if hasattr(value, "isoformat"):
            return value.isoformat(timespec="seconds")
    except Exception:
        pass
    return str(value)


def mark_startup_phase(phase: str, *, in_progress: bool | None = None, message: str | None = None) -> None:
    phase_text = str(phase or "UNKNOWN").upper()
    with _REST_STATUS_LOCK:
        _CONNECTION_STATUS["startup_phase"] = phase_text
        if in_progress is None:
            _CONNECTION_STATUS["startup_in_progress"] = phase_text not in {"READY", "IDLE", "FAILED"}
        else:
            _CONNECTION_STATUS["startup_in_progress"] = bool(in_progress)
        if message:
            _CONNECTION_STATUS["history_message"] = str(message)
    _log(f"[StartupRecovery] phase={phase_text}")


def _update_rest_status(
    *,
    state: str,
    message: str,
    circuit_open: bool | None = None,
    retry_after=None,
    last_error: str | None = None,
    endpoint: str | None = None,
) -> None:
    with _REST_STATUS_LOCK:
        _CONNECTION_STATUS["rest_state"] = str(state or "UNKNOWN").upper()
        _CONNECTION_STATUS["rest_message"] = str(message or "")
        _CONNECTION_STATUS["rest_last_error"] = last_error
        _CONNECTION_STATUS["rest_last_endpoint"] = endpoint
        if circuit_open is not None:
            _CONNECTION_STATUS["rest_circuit_open"] = bool(circuit_open)
        _CONNECTION_STATUS["rest_retry_after"] = _iso_or_none(retry_after)


def _update_history_status(
    *,
    state: str,
    message: str,
    in_progress: bool | None = None,
    paused_until=None,
    last_error: str | None = None,
) -> None:
    with _REST_STATUS_LOCK:
        _CONNECTION_STATUS["history_state"] = str(state or "UNKNOWN").upper()
        _CONNECTION_STATUS["history_message"] = str(message or "")
        _CONNECTION_STATUS["history_last_error"] = last_error
        if in_progress is not None:
            _CONNECTION_STATUS["history_recovery_in_progress"] = bool(in_progress)
        _CONNECTION_STATUS["history_recovery_paused_until"] = _iso_or_none(paused_until)


def session_is_valid(session_health: dict | None = None) -> bool:
    health = session_health or get_broker_session_health()
    auth_state = str(health.get("auth_state") or "UNKNOWN").upper()
    return (
        auth_state in {"AUTHENTICATED", "AUTH_UNCONFIRMED"}
        and bool(health.get("client_available"))
        and bool(health.get("jwt_available"))
    )


def get_connection_health_snapshot() -> dict:
    snapshot = get_connection_status()
    session_health = get_broker_session_health()
    ws_health = get_websocket_health()
    snapshot["session_valid"] = session_is_valid(session_health)
    snapshot["auth_valid"] = snapshot["session_valid"]
    snapshot["websocket_state"] = ws_health.get("state", "UNKNOWN")
    snapshot["websocket_fresh"] = bool(ws_health.get("fresh"))
    snapshot["websocket_connected"] = bool(ws_health.get("connected"))
    snapshot["last_tick_age_sec"] = ws_health.get("last_tick_age_sec")
    return snapshot

# ── Package check ──────────────────────────────────────────────────────────────
try:
    from SmartApi import SmartConnect
    import pyotp
    SMARTAPI_AVAILABLE = True
    _CONNECTION_STATUS["packages_ok"] = True

    # Suppress SmartConnect's logzero file handler.
    # The SmartBot version of api_helper configured logzero to write to
    # execution_monitor.log; remove any such file handlers so logs only
    # go to the console (and our own _RETRY_LOG deque).
    try:
        import logging
        from logzero import logger as _lz_logger
        for _h in list(_lz_logger.handlers):
            if isinstance(_h, logging.FileHandler):
                _lz_logger.removeHandler(_h)
    except Exception:
        pass

except ImportError:
    SMARTAPI_AVAILABLE = False
    _missing = []
    try:
        from SmartApi import SmartConnect
    except ImportError:
        _missing.append("smartapi-python")
    try:
        import pyotp
    except ImportError:
        _missing.append("pyotp")
    _CONNECTION_STATUS["state"]   = "failed"
    _CONNECTION_STATUS["message"] = f"Missing packages: {', '.join(_missing)}"
    _CONNECTION_STATUS["error"]   = f"Run: pip install {' '.join(_missing)}"
    print(f"\n{'='*60}\nERROR: Missing packages: {', '.join(_missing)}\nRun: pip install {' '.join(_missing)}\n{'='*60}\n")


def get_connection_status() -> dict:
    """Return a copy of the current connection status dict for the UI."""
    return dict(_CONNECTION_STATUS)


def classify_broker_error(error_or_response) -> str:
    text = ""
    payload = None
    if isinstance(error_or_response, dict):
        payload = error_or_response
        text = " ".join(
            str(payload.get(key, "") or "")
            for key in ("message", "error", "status", "code", "errorcode")
        )
    else:
        text = str(error_or_response or "")
    lowered = text.lower()

    auth_markers = (
        "invalid token",
        "token expired",
        "jwt expired",
        "session expired",
        "unauthorized",
        "authentication failed",
        "invalid jwt",
        "invalid session",
        "refresh token expired",
        "refresh token invalid",
        "access token expired",
    )
    if any(marker in lowered for marker in auth_markers):
        return "AUTH_INVALID"
    if "too many requests" in lowered or "rate limit" in lowered or "429" in lowered or "exceeding access rate" in lowered:
        return "RATE_LIMITED"
    if "timeout" in lowered or "timed out" in lowered:
        return "TIMEOUT"
    if any(marker in lowered for marker in ("name or service not known", "dns", "connection aborted", "connection reset", "network is unreachable", "proxyerror", "winerror 10061")):
        return "NETWORK_ERROR"
    if any(marker in lowered for marker in ("invalid instrument", "symbol token not found", "ab4046")):
        return "INVALID_INSTRUMENT"
    if "not found" in lowered or "404" in lowered:
        return "NOT_FOUND"
    if any(marker in lowered for marker in ("service unavailable", "internal server error", "bad gateway", "gateway", "server error")):
        return "SERVICE_ERROR"
    if payload is not None and payload.get("status") is False:
        return "AUTH_UNCONFIRMED"
    return "UNKNOWN"


def get_broker_credentials_status() -> dict:
    refresh_runtime_credentials()
    return {
        "configured": bool(API_KEY and CLIENT_ID and PIN and TOTP_SECRET),
        "source": _CONNECTION_STATUS.get("credential_mode", _CREDENTIAL_SOURCE),
        "client_id_masked": mask_secret(CLIENT_ID),
    }


def save_broker_credentials(api_key: str, client_id: str, pin: str, totp_secret: str) -> None:
    save_secure_broker_credentials(
        {
            "API_KEY": _clean_env(api_key),
            "CLIENT_ID": _clean_env(client_id),
            "PIN": _clean_env(pin),
            "TOTP_SECRET": _clean_env(totp_secret),
        }
    )
    refresh_runtime_credentials()
    _SESSION.invalidate(reason="credentials_updated")


def clear_broker_credentials() -> None:
    clear_secure_broker_credentials()
    refresh_runtime_credentials()
    _SESSION.invalidate(reason="credentials_cleared")


# ── File paths ─────────────────────────────────────────────────────────────────
BASE_DIR = str(SOURCE_ROOT)
TOKEN_MAP_FILE = str(RUNTIME_TOKEN_MAP_FILE)
NFO_TOKEN_MAP_FILE = str(RUNTIME_NFO_TOKEN_MAP_FILE)
# ── Database lives in data/ subfolder ────────────────────────────────────────
# When you update the tool by copying .py files, data/ is never overwritten.
# Your complete trade history (trade_history, open_live_alerts, candle data)
# is safe across ALL future version updates.
ensure_runtime_dirs()
_DATA_DIR = str(DB_PATH.parent)
DB_FILE = str(DB_PATH)

_ORIG_SQLITE_CONNECT = sqlite3.connect


def _configure_sqlite_connection(conn: sqlite3.Connection) -> sqlite3.Connection:
    try:
        conn.execute("PRAGMA busy_timeout=30000")
    except Exception:
        pass
    return conn


def _sqlite_connect(*args, **kwargs):
    conn = _ORIG_SQLITE_CONNECT(*args, **kwargs)
    return _configure_sqlite_connection(conn)


sqlite3.connect = _sqlite_connect

# ── Alert Rejection Statistics ───────────────────────────────────────────────
# Counters incremented by every gate in _register_live_alert().
# Read by the Alert Rejection Monitor panel in the dashboard.
_alert_rejection_stats: dict = {
    "spot_stale":   0,   # Gate 0: spot age > 30s
    "signal_ttl":   0,   # Gate 0b: signal age > 30s
    "cooldown":     0,   # Gate: contract in cooldown period
    "sl_sanity":    0,   # Gate A: SL >= entry
    "neg_target":   0,   # Gate A2: negative target
    "portfolio":    0,   # Gate: max positions / exposure
    "too_early":    0,   # Gate B: < 10 min since market open
    "market_hours": 0,   # Gate: outside 09:15-15:15 (ALERT_CUTOFF_TIME)
    "acc_filter":   0,   # accuracy filter
    "dedup":        0,   # duplicate contract already open
    "low_confidence": 0, # v88: live Confidence score below Min Accuracy Filter
    "candle_stale": 0,   # v95: option candle stale at registration (cross-session or intra-day)
}

# v95 FIX: Granular rejection event log.  Each entry is a dict with full context.
# Capped at _REJECTION_LOG_MAX entries (circular overwrite of oldest).
# Populated by dashboard._log_signal_rejection() and the candle-stale guard.
# Read by Alert Rejection Monitor "View Detail" expander in sidebar.
_alert_rejection_log: list = []
_REJECTION_LOG_MAX: int = 500

# v95 FIX: Block historical candle API calls during live market hours.
# In live market the system must use MarketCache WS ticks + existing DB candles.
# Historical fetching is only valid at session startup (DB empty) or from the
# Backtesting tab.  The dashboard sets this True once spot_df is populated.
# v96: DEPRECATED — no longer read anywhere. Was used in v95 to block ALL
# historical fetches during live market, which broke strategy indicators by
# starving them of fresh candles. Kept only so external code/scripts that may
# reference this name don't break; safe to delete in a future cleanup pass.
_BLOCK_HISTORY_IN_LIVE: bool = False

# v96c: Thread-safe bridge for Guardian Authority Mode.
# Streamlit session_state is NOT accessible from background threads (Guardian
# watchdog and each TradeGuardianBot run in daemon threads). The dashboard
# sidebar writes this flag on every rerun via the global toggle, so the
# watchdog can read the current value without touching session_state.
_GLOBAL_AUTHORITY_MODE: bool = False
_GLOBAL_AUTHORITY_SETTINGS: dict = {
    "mode": "SELECTIVE",
    "state": "NORMAL",
    "shadow_mode": False,
}

# ── DB Write Serialisation Lock ───────────────────────────────────────────────
# SQLite allows concurrent reads but serialises writes. Under live-market stress
# (Alert → Guardian → Analytics → Dashboard all writing simultaneously) the
# default 5s timeout causes "database is locked" errors. This lock ensures all
# write operations queue up in the same Python process so SQLite never sees
# concurrent writers from our threads.
_DB_WRITE_LOCK = threading.Lock()

def _db_write(fn, *args, **kwargs):
    """Execute a DB-writing callable under the serialisation lock."""
    with _DB_WRITE_LOCK:
        return fn(*args, **kwargs)

TIMEFRAME_MAP = {
    "1m":  "ONE_MINUTE",
    "3m":  "THREE_MINUTE",
    "5m":  "FIVE_MINUTE",
    "10m": "TEN_MINUTE",
    "15m": "FIFTEEN_MINUTE",
    "30m": "THIRTY_MINUTE",
    "1H":  "ONE_HOUR",
    "1D":  "ONE_DAY",
}

MAJOR_INDICES = {
    "NIFTY 50":   {"token": "99926000", "tradingsymbol": "Nifty 50",        "exch": "NSE"},
    "NIFTY":      {"token": "99926000", "tradingsymbol": "Nifty 50",        "exch": "NSE"},
    "BANK NIFTY": {"token": "99926009", "tradingsymbol": "Nifty Bank",      "exch": "NSE"},
    "BANKNIFTY":  {"token": "99926009", "tradingsymbol": "Nifty Bank",      "exch": "NSE"},
    "FINNIFTY":   {"token": "99926037", "tradingsymbol": "Nifty Fin Service","exch": "NSE"},
    "SENSEX":     {"token": "99919000", "tradingsymbol": "SENSEX",          "exch": "BSE"},
}

# ══════════════════════════════════════════════════════════════════════════════
# RATE LIMITER
# ══════════════════════════════════════════════════════════════════════════════
class _RateLimiter:
    def __init__(self):
        self.MIN_INTERVAL = 0.7
        self.MAX_WAIT     = 30.0
        self._lock        = threading.Lock()
        self._last_call   = 0.0

    def acquire(self):
        deadline = time.monotonic() + self.MAX_WAIT
        while True:
            with self._lock:
                now = time.monotonic()
                if now - self._last_call >= self.MIN_INTERVAL:
                    self._last_call = now
                    return
                wait = self.MIN_INTERVAL - (now - self._last_call)
            time.sleep(min(wait, 0.05))
            if time.monotonic() > deadline:
                raise TimeoutError("Rate limiter: slot not acquired within 30s")

    def set_rate(self, cps: float):
        self.MIN_INTERVAL = max(0.2, 1.0 / cps)

_RATE_LIMITER = _RateLimiter()

# ══════════════════════════════════════════════════════════════════════════════
# CIRCUIT BREAKER
# ══════════════════════════════════════════════════════════════════════════════
# ── Lot Size ─────────────────────────────────────────────────────────────────
# NSE revises NIFTY lot size periodically. Keep it here as the single source
# of truth. Dashboard sidebar lets the user override it per-session.
NIFTY_LOT_SIZE = 65   # Updated: was 75. Verify with NSE before each expiry.


# ── Position Sizing Engine ────────────────────────────────────────────────────

def compute_position_size(
    mode:              str,    # "fixed" | "capital" | "risk"
    entry_price:       float,
    sl_price:          float,
    lot_size:          int   = NIFTY_LOT_SIZE,
    fixed_lots:        int   = 1,
    capital_per_trade: float = 25_000.0,
    risk_pct:          float = 1.0,      # % of account capital
    account_capital:   float = 5_00_000.0,
) -> dict:
    """
    Compute position size for an F&O trade.

    Returns a dict with:
        lots              – number of lots to trade
        qty               – total quantity (lots × lot_size)
        lot_size          – lot size used
        capital_required  – entry_price × qty (margin approximate)
        risk_per_lot      – (entry - SL) × lot_size in ₹
        risk_total        – risk_per_lot × lots in ₹
        risk_pct_actual   – risk_total / account_capital × 100
        note              – human-readable sizing explanation
    """
    sl_dist = max(entry_price - sl_price, 0.01) if sl_price > 0 else 0.01

    if mode == "fixed":
        lots = max(1, int(fixed_lots))
        note = f"Fixed {lots} lot(s)"

    elif mode == "capital":
        one_lot_cost = entry_price * lot_size
        lots = max(1, int(capital_per_trade / one_lot_cost)) if one_lot_cost > 0 else 1
        note = (f"₹{capital_per_trade:,.0f} ÷ ₹{one_lot_cost:,.0f}/lot = {lots} lot(s)")

    elif mode == "risk":
        max_risk_rs    = account_capital * risk_pct / 100
        risk_per_lot   = sl_dist * lot_size
        lots = max(1, int(max_risk_rs / risk_per_lot)) if risk_per_lot > 0 else 1
        note = (f"₹{max_risk_rs:,.0f} max risk ({risk_pct}% of "
                f"₹{account_capital:,.0f}) ÷ ₹{risk_per_lot:,.0f}/lot = {lots} lot(s)")
    else:
        lots = 1
        note = "Default 1 lot"

    qty              = lots * lot_size
    capital_required = entry_price * qty
    risk_total       = sl_dist * qty
    risk_pct_actual  = (risk_total / account_capital * 100) if account_capital > 0 else 0

    return {
        "lots":             lots,
        "qty":              qty,
        "lot_size":         lot_size,
        "capital_required": round(capital_required, 2),
        "risk_per_lot":     round(sl_dist * lot_size, 2),
        "risk_total":       round(risk_total, 2),
        "risk_pct_actual":  round(risk_pct_actual, 3),
        "note":             note,
    }


def build_premium_ladder(
    ce_target: str,
    pe_target: str,
    live_feed,
    strike_step: int = 50,
    n_each_side: int = 2,
) -> dict:
    """
    Build ATM ± n_each_side premium ladder for CE and PE.

    Reads LIVE_FEED prices for surrounding strikes.
    Returns:
        {
          "CE": {"ATM-2": (price, age), "ATM-1": ..., "ATM": ..., "ATM+1": ..., "ATM+2": ...},
          "PE": {"ATM-2": (price, age), ...},
          "migration": {
              "ce_trend": "bullish_expansion" | "bearish" | "neutral",
              "pe_trend": ...,
              "bull_bonus": 0-30,   # add to BullScore
              "summary": "str",
          }
        }
    """
    import re as _re, time as _t
    result = {"CE": {}, "PE": {}, "migration": {
        "ce_trend": "neutral", "pe_trend": "neutral",
        "bull_bonus": 0, "summary": ""}}

    if not ce_target or not pe_target:
        return result

    ce_m = _re.match(r"NIFTY(\d{2}[A-Z]{3}\d{2})(\d+)CE", ce_target)
    if not ce_m:
        return result

    expiry = ce_m.group(1)
    atm_ce = int(ce_m.group(2))
    atm_pe = int(_re.match(r"NIFTY\d{2}[A-Z]{3}\d{2}(\d+)PE", pe_target).group(1)) if pe_target else atm_ce

    offsets = [("ATM-2", -2), ("ATM-1", -1), ("ATM", 0), ("ATM+1", 1), ("ATM+2", 2)]

    # Collect CE ladder
    ce_prices = []
    for label, off in offsets:
        strike  = atm_ce + off * strike_step
        sym     = f"NIFTY{expiry}{strike}CE"
        entry   = live_feed._prices.get(sym.upper())
        if entry:
            price, ts = entry
            age = _t.time() - ts
        else:
            price, age = 0.0, 999.0
        result["CE"][label] = (price, age)
        ce_prices.append(price)

    # Collect PE ladder
    pe_prices = []
    for label, off in offsets:
        strike  = atm_pe + off * strike_step
        sym     = f"NIFTY{expiry}{strike}PE"
        entry   = live_feed._prices.get(sym.upper())
        if entry:
            price, ts = entry
            age = _t.time() - ts
        else:
            price, age = 0.0, 999.0
        result["PE"][label] = (price, age)
        pe_prices.append(price)

    # ── Premium Migration Analysis ─────────────────────────────────────────
    # Compare ATM to ATM+1/+2 for CE: if higher strikes gaining more premium,
    # money is flowing INTO OTM calls → bullish momentum expansion.
    # Compare ATM to ATM-1/-2 for PE: if lower strikes gaining, bearish flow.
    def _safe_ratio(a, b):
        return (a / b - 1) * 100 if b > 0 and a > 0 else 0.0

    ce_atm   = ce_prices[2]   # index 2 = ATM
    ce_plus1 = ce_prices[3]   # ATM+1
    ce_plus2 = ce_prices[4]   # ATM+2
    pe_atm   = pe_prices[2]
    pe_minus1= pe_prices[1]   # ATM-1 (bearish OTM)
    pe_minus2= pe_prices[0]   # ATM-2

    # CE skew: positive means OTM CE is expensive relative to ATM → bullish
    ce_skew = _safe_ratio(ce_plus1, ce_atm) - _safe_ratio(ce_plus2, ce_atm)
    # PE skew: positive means OTM PE is expensive relative to ATM → bearish
    pe_skew = _safe_ratio(pe_minus1, pe_atm) - _safe_ratio(pe_minus2, pe_atm)

    # Expansion: if ATM+1 AND ATM+2 premiums are expanding faster than ATM
    ce_expansion = (ce_plus1 > ce_atm * 0.6 and ce_plus2 > ce_atm * 0.35)
    pe_expansion = (pe_minus1 > pe_atm * 0.6 and pe_minus2 > pe_atm * 0.35)

    # BullScore bonus: +0..+25 for bullish CE flow, -0..-25 for PE dominance
    bull_bonus = 0
    summary_parts = []

    if ce_atm > 0 and all(p > 0 for p in [ce_plus1, ce_plus2]):
        ce_pct_plus1 = (ce_plus1 / ce_atm) * 100
        ce_pct_plus2 = (ce_plus2 / ce_atm) * 100
        if ce_pct_plus2 > 40 and ce_expansion:
            # ATM+2 has meaningful premium → call buying up the chain = bullish
            bull_bonus += 15
            ce_trend = "bullish_expansion"
            summary_parts.append(f"CE ladder bullish ({ce_pct_plus1:.0f}%→{ce_pct_plus2:.0f}%)")
        elif ce_pct_plus1 > 55:
            bull_bonus += 8
            ce_trend = "bullish_mild"
            summary_parts.append(f"CE mild bullish skew")
        else:
            ce_trend = "neutral"
    else:
        ce_trend = "neutral"

    if pe_atm > 0 and all(p > 0 for p in [pe_minus1, pe_minus2]):
        pe_pct_minus1 = (pe_minus1 / pe_atm) * 100
        pe_pct_minus2 = (pe_minus2 / pe_atm) * 100
        if pe_pct_minus2 > 40 and pe_expansion:
            bull_bonus -= 15
            pe_trend = "bearish_expansion"
            summary_parts.append(f"PE ladder bearish ({pe_pct_minus1:.0f}%→{pe_pct_minus2:.0f}%)")
        elif pe_pct_minus1 > 55:
            bull_bonus -= 8
            pe_trend = "bearish_mild"
            summary_parts.append(f"PE mild bearish skew")
        else:
            pe_trend = "neutral"
    else:
        pe_trend = "neutral"

    result["migration"] = {
        "ce_trend":   ce_trend,
        "pe_trend":   pe_trend,
        "bull_bonus": max(-25, min(25, bull_bonus)),
        "summary":    " | ".join(summary_parts) if summary_parts else "Neutral ladder",
    }
    return result


def check_portfolio_risk(
    open_alerts:      dict,
    new_entry:        float,
    new_lots:         int,
    lot_size:         int   = NIFTY_LOT_SIZE,
    account_capital:  float = 5_00_000.0,
    max_positions:    int   = 3,
    max_exposure_pct: float = 50.0,
) -> tuple:
    """
    Check if a new trade is within portfolio risk limits.
    Returns (allowed: bool, reason: str).
    """
    n_open = len(open_alerts)
    if n_open >= max_positions:
        return False, f"Max {max_positions} positions already open ({n_open} active)"

    # Current capital deployed across all open positions
    current_exposure = 0.0
    for _c, _a in open_alerts.items():
        _lots_a  = int(_a.get("_lots", 1))
        _entry_a = float(str(_a.get("Entry", "0")).replace("₹","").replace(",","") or 0)
        current_exposure += _lots_a * lot_size * _entry_a

    new_exposure   = new_lots * lot_size * new_entry
    total_exposure = current_exposure + new_exposure
    max_allowed    = account_capital * max_exposure_pct / 100

    if total_exposure > max_allowed:
        used_pct = total_exposure / account_capital * 100
        return False, (f"Exposure ₹{total_exposure:,.0f} ({used_pct:.0f}%) "
                       f"would exceed {max_exposure_pct:.0f}% limit "
                       f"(₹{max_allowed:,.0f})")

    return True, "OK"


# ── Trading Mode ─────────────────────────────────────────────────────────────
# Module-level flag — readable from background threads (Guardian, Watchdog).
# Defaults to "paper". Dashboard calls set_trading_mode() when toggle changes.
_TRADING_MODE: str = "paper"   # SAFE DEFAULT — never accidentally send real orders

def set_trading_mode(mode: str) -> None:
    """Called by dashboard when the Paper/Live Trading toggle changes."""
    global _TRADING_MODE
    _TRADING_MODE = "live" if mode.lower() == "live" else "paper"
    _log(f"[TradingMode] ← {_TRADING_MODE.upper()} mode activated")

def is_paper_trading() -> bool:
    """Returns True when in Paper Trading mode (default). Thread-safe."""
    return _TRADING_MODE != "live"


class _CircuitBreaker:
    """
    Two-mode protection:
    Mode 1 RATE_LIMITED — Too many requests (AB1021): pause 90s.
    Mode 2 NETWORK_OFFLINE — DNS/connection failure: don't count as rate limit,
           show NETWORK OFFLINE, retry connectivity every 30s.
    """
    FAILURE_THRESHOLD = 4
    RECOVERY_SECONDS  = 90
    NETWORK_RETRY_S   = 30

    def __init__(self):
        self._lock          = threading.Lock()
        self._failures      = 0
        self._open_until    = 0.0
        self._offline       = False
        self._offline_until = 0.0

    def _is_net_err(self, err: str) -> bool:
        _sigs = ["getaddrinfo failed","NameResolutionError","Failed to resolve",
                 "Name or service not known","Errno 11001","Errno 11004","Errno -2",
                 "Max retries exceeded","ConnectionRefusedError","Network is unreachable"]
        s = str(err).lower()
        return any(x.lower() in s for x in _sigs)

    def record_success(self):
        with self._lock:
            self._failures      = 0
            self._open_until    = 0.0
            if self._offline:
                self._offline       = False
                self._offline_until = 0.0
                _CONNECTION_STATUS["state"]   = "online"
                _CONNECTION_STATUS["message"] = "Network restored"
                print("[Network] ONLINE - connectivity restored")
            _update_rest_status(
                state="HEALTHY",
                message="REST healthy",
                circuit_open=False,
                retry_after=None,
                last_error=None,
            )
            if _CONNECTION_STATUS.get("history_state") in {"PAUSED", "RATE_LIMITED"}:
                _update_history_status(
                    state="READY",
                    message="History retry window reopened",
                    in_progress=False,
                    paused_until=None,
                    last_error=None,
                )

    def record_failure(self, error_str: str = "", *, endpoint: str = "", category: str = "GENERAL"):
        with self._lock:
            if self._is_net_err(error_str):
                if not self._offline:
                    self._offline       = True
                    self._offline_until = time.time() + self.NETWORK_RETRY_S
                    msg = "NETWORK OFFLINE — DNS/internet unavailable"
                    print(f"[Network] {msg}")
                    _CONNECTION_STATUS["state"]   = "offline"
                    _CONNECTION_STATUS["message"] = msg
                    _update_rest_status(
                        state="NETWORK_OFFLINE",
                        message=msg,
                        circuit_open=True,
                        retry_after=datetime.fromtimestamp(self._offline_until),
                        last_error=str(error_str or msg),
                        endpoint=endpoint or None,
                    )
                return  # never count network loss as rate-limit failure
            self._failures += 1
            if self._failures >= self.FAILURE_THRESHOLD:
                self._open_until = time.time() + self.RECOVERY_SECONDS
                _RATE_LIMITER.set_rate(0.4)
                msg = f"Circuit breaker OPEN — pausing API for {self.RECOVERY_SECONDS}s"
                print(f"[CircuitBreaker] {msg}")
                retry_after = datetime.fromtimestamp(self._open_until)
                _update_rest_status(
                    state="RATE_LIMITED" if _is_rate_limit(str(error_str or "")) else "DEGRADED",
                    message=msg,
                    circuit_open=True,
                    retry_after=retry_after,
                    last_error=str(error_str or msg),
                    endpoint=endpoint or None,
                )
                if str(category or "").upper() == _HISTORY_REST_CATEGORY:
                    _update_history_status(
                        state="PAUSED",
                        message="History warmup paused by shared REST cooldown",
                        in_progress=False,
                        paused_until=retry_after,
                        last_error=str(error_str or msg),
                    )
                _log(
                    f"[RESTHealth] state={_CONNECTION_STATUS.get('rest_state')} endpoint={endpoint or 'unknown'} "
                    f"cooldown_until={_CONNECTION_STATUS.get('rest_retry_after')} "
                    f"auth_state={_CONNECTION_STATUS.get('auth_state')} "
                    f"websocket_state={get_websocket_health().get('state', 'UNKNOWN')}"
                )
                _log(
                    f"[BrokerSession] PRESERVE classification={classify_broker_error(error_str)} "
                    f"generation={_CONNECTION_STATUS.get('session_generation', 0)}"
                )

    def is_open(self) -> bool:
        with self._lock:
            if self._offline:
                if time.time() >= self._offline_until:
                    self._offline_until = time.time() + self.NETWORK_RETRY_S
                    return False   # probe attempt
                return True
            if self._open_until and time.time() < self._open_until:
                return True
            if self._open_until and time.time() >= self._open_until:
                self._failures   = 0
                self._open_until = 0.0
                _RATE_LIMITER.set_rate(2.0)
                print("[CircuitBreaker] CLOSED - resuming.")
                _update_rest_status(
                    state="HEALTHY",
                    message="REST cooldown expired",
                    circuit_open=False,
                    retry_after=None,
                    last_error=None,
                )
            return False

    @property
    def is_network_offline(self) -> bool:
        with self._lock:
            return self._offline

    def retry_after(self):
        with self._lock:
            target = self._offline_until if self._offline else self._open_until
            if not target:
                return None
            return datetime.fromtimestamp(target)

_CIRCUIT = _CircuitBreaker()

# ══════════════════════════════════════════════════════════════════════════════
# RETRY LOG
# ══════════════════════════════════════════════════════════════════════════════
_RETRY_LOG = collections.deque(maxlen=500)

def _log(msg: str):
    ts = datetime.now().strftime("%H:%M:%S")
    entry = f"{ts} | {msg}"
    _RETRY_LOG.appendleft(entry)
    safe_msg = unicodedata.normalize("NFKD", msg).encode("ascii", "ignore").decode("ascii")
    _API_LOGGER.info(safe_msg or msg.encode("ascii", "backslashreplace").decode("ascii"))

def get_retry_logs(limit: int = 100):
    return list(_RETRY_LOG)[:limit]

# Per-symbol locks
_SYMBOL_LOCKS      = {}
_SYMBOL_LOCKS_LOCK = threading.Lock()

def _get_symbol_lock(token: str):
    with _SYMBOL_LOCKS_LOCK:
        if token not in _SYMBOL_LOCKS:
            _SYMBOL_LOCKS[token] = threading.Lock()
        return _SYMBOL_LOCKS[token]

# ══════════════════════════════════════════════════════════════════════════════
# SESSION MANAGER — fixes generateToken() missing call
# ══════════════════════════════════════════════════════════════════════════════
class _SessionManager:
    SESSION_TTL    = 12 * 3600
    LOGIN_COOLDOWN = 5
    REAUTH_BACKOFF = (0, 15, 60, 300)

    def __init__(self):
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._api = None
        self._login_time = None
        self._last_attempt = 0.0
        self._auth_token = ""
        self._refresh_token = ""
        self._feed_token = ""
        self._session_generation = 0
        self._login_count = 0
        self._auth_state = "NOT_STARTED"
        self._last_auth_success = None
        self._last_auth_failure = None
        self._last_reauth_reason = None
        self._last_reauth_evidence = None
        self._login_in_progress = False
        self._reauth_in_progress = False
        self._next_login_eligible_at = 0.0
        self._reauth_attempts = 0
        self._reuse_log_by_consumer = {}

    def _update_connection_status_locked(self):
        _CONNECTION_STATUS["auth_state"] = self._auth_state
        _CONNECTION_STATUS["session_generation"] = int(self._session_generation or 0)
        _CONNECTION_STATUS["login_count"] = int(self._login_count or 0)
        _CONNECTION_STATUS["login_timestamp"] = self._login_time.strftime("%H:%M:%S") if self._login_time else None
        _CONNECTION_STATUS["last_auth_success"] = self._last_auth_success
        _CONNECTION_STATUS["last_auth_failure"] = self._last_auth_failure
        _CONNECTION_STATUS["last_reauth_reason"] = self._last_reauth_reason
        _CONNECTION_STATUS["login_in_progress"] = bool(self._login_in_progress)
        _CONNECTION_STATUS["reauth_in_progress"] = bool(self._reauth_in_progress)
        _CONNECTION_STATUS["client_available"] = self._api is not None
        _CONNECTION_STATUS["jwt_available"] = bool(self._auth_token)
        _CONNECTION_STATUS["refresh_token_available"] = bool(self._refresh_token)
        _CONNECTION_STATUS["feed_token_available"] = bool(self._feed_token)

    def _build_evidence(self, *, source: str, operation: str, error_or_response=None, classification: str | None = None) -> dict:
        message = ""
        error_code = ""
        if isinstance(error_or_response, dict):
            message = str(error_or_response.get("message", "") or error_or_response.get("error", "") or "")
            error_code = str(error_or_response.get("code", "") or error_or_response.get("errorcode", "") or "")
        elif error_or_response is not None:
            message = str(error_or_response)
        return {
            "source": str(source or "unknown"),
            "operation": str(operation or "unknown"),
            "error_code": error_code,
            "message": message[:240],
            "classification": str(classification or classify_broker_error(error_or_response)),
            "timestamp": datetime.now().isoformat(timespec="seconds"),
        }

    def _session_usable_locked(self) -> bool:
        if self._api is None or self._login_time is None:
            return False
        if not self._auth_token or not self._feed_token:
            return False
        if self._auth_state not in ("AUTHENTICATED", "AUTH_UNCONFIRMED"):
            return False
        return (datetime.now() - self._login_time).total_seconds() < self.SESSION_TTL

    def _log_reuse(self, consumer: str):
        if not consumer:
            return
        now_ts = time.time()
        last_ts = float(self._reuse_log_by_consumer.get(consumer, 0.0) or 0.0)
        if (now_ts - last_ts) < 60.0:
            return
        self._reuse_log_by_consumer[consumer] = now_ts
        _log(f"[BrokerSession] REUSE generation={self._session_generation} consumers={consumer}")

    def _credentials_ok(self) -> bool:
        refresh_runtime_credentials()
        ok = bool(API_KEY and CLIENT_ID and PIN and TOTP_SECRET)
        if not ok:
            missing = [n for n, v in [("API_KEY", API_KEY), ("CLIENT_ID", CLIENT_ID),
                                       ("PIN", PIN), ("TOTP_SECRET", TOTP_SECRET)] if not v]
            _CONNECTION_STATUS["state"]   = "failed"
            _CONNECTION_STATUS["message"] = f"Broker credentials missing: {', '.join(missing)}"
            _CONNECTION_STATUS["error"]   = "Save encrypted broker credentials from the desktop UI."
        return ok

    def get_session_health(self) -> dict:
        with self._lock:
            return {
                "auth_state": self._auth_state,
                "session_generation": int(self._session_generation or 0),
                "login_count": int(self._login_count or 0),
                "login_timestamp": self._login_time.isoformat(timespec="seconds") if self._login_time else None,
                "last_auth_success": self._last_auth_success,
                "last_auth_failure": self._last_auth_failure,
                "last_reauth_reason": self._last_reauth_reason,
                "reauth_in_progress": bool(self._reauth_in_progress),
                "login_in_progress": bool(self._login_in_progress),
                "client_available": self._api is not None,
                "jwt_available": bool(self._auth_token),
                "refresh_token_available": bool(self._refresh_token),
                "feed_token_available": bool(self._feed_token),
                "next_login_eligible_at": self._next_login_eligible_at,
            }

    def ensure_authenticated(self, reason: str = "general", consumer: str = "", force_login: bool = False):
        if not SMARTAPI_AVAILABLE:
            return None

        with self._cond:
            if (not force_login) and self._session_usable_locked():
                self._log_reuse(consumer)
                return self._api
            while self._login_in_progress:
                self._cond.wait(timeout=10.0)
                if (not force_login) and self._session_usable_locked():
                    self._log_reuse(consumer)
                    return self._api
            if not self._credentials_ok():
                self._update_connection_status_locked()
                return None
            now_ts = time.time()
            if (not force_login) and now_ts < self._next_login_eligible_at:
                self._update_connection_status_locked()
                return self._api if self._session_usable_locked() else None
            since_last = now_ts - self._last_attempt
            if (not force_login) and since_last < self.LOGIN_COOLDOWN:
                self._next_login_eligible_at = now_ts + (self.LOGIN_COOLDOWN - since_last)
                self._update_connection_status_locked()
                return self._api if self._session_usable_locked() else None
            self._login_in_progress = True
            is_reauth = self._session_generation > 0 and self._auth_state in ("AUTH_EXPIRED", "REAUTHENTICATING", "AUTH_FAILED")
            self._reauth_in_progress = bool(is_reauth)
            self._auth_state = "REAUTHENTICATING" if is_reauth else "AUTHENTICATING"
            generation_target = int(self._session_generation or 0) + 1
            _CONNECTION_STATUS["state"] = "connecting"
            _CONNECTION_STATUS["message"] = "Attempting login..."
            _CONNECTION_STATUS["last_attempt"] = datetime.now().strftime("%H:%M:%S")
            self._update_connection_status_locked()
        _log(f"[BrokerSession] {'REAUTH_START' if is_reauth else 'LOGIN_START'} generation_target={generation_target} reason={reason or 'general'}")
        try:
            return self._do_login(reason=reason, generation_target=generation_target)
        finally:
            with self._cond:
                self._login_in_progress = False
                self._reauth_in_progress = False
                self._update_connection_status_locked()
                self._cond.notify_all()

    # ── Core login — FIXED: calls generateToken(refreshToken) ─────────────────
    def _do_login(self, *, reason: str, generation_target: int):
        try:
            self._last_attempt = time.time()
            _log(f"[Login] Connecting as {mask_secret(CLIENT_ID)} with API key {mask_secret(API_KEY)}")
            api  = SmartConnect(api_key=API_KEY)

            # ── PROXY FIX: kill Windows registry proxy on SmartConnect's session ─
            # requests reads IE/system proxy from Windows registry by default.
            # A stale proxy at 127.0.0.1:9 causes ProxyError / WinError 10061.
            _sess_obj = (getattr(api, '_SmartConnect__session', None) or
                         getattr(api, 'reqsession', None) or
                         getattr(api, 'session',    None) or
                         getattr(api, '_session',   None))
            if _sess_obj and hasattr(_sess_obj, 'trust_env'):
                _sess_obj.trust_env = False
                _sess_obj.proxies   = {"http": "", "https": ""}
                _log("[Login] ✅ trust_env=False — Windows proxy bypassed")
            else:
                _log("[Login] ⚠ Could not locate SmartConnect session object")

            totp = pyotp.TOTP(TOTP_SECRET).now()
            _log(f"[Login] TOTP generated: {mask_secret(totp, visible_prefix=0, placeholder='(empty)')}")

            data = api.generateSession(CLIENT_ID, PIN, totp)
            _log(f"[Login] generateSession response status: {data.get('status')} | msg: {data.get('message','')}")

            if data.get("status") is False or not data.get("data"):
                err = data.get("message", "Unknown error from generateSession")
                _log(f"[Login] FAILED — {err}")
                with self._lock:
                    self._auth_state = "AUTH_FAILED"
                    self._last_auth_failure = datetime.now().isoformat(timespec="seconds")
                    _CONNECTION_STATUS["state"] = "failed"
                    _CONNECTION_STATUS["message"] = f"Login failed: {err}"
                    _CONNECTION_STATUS["error"] = err
                    self._update_connection_status_locked()
                _CIRCUIT.record_failure(err)
                return None

            # ── CRITICAL FIX: must call generateToken to set accessToken ──
            refresh_token = data["data"].get("refreshToken", "")
            _log(f"[Login] Calling generateToken with refreshToken...")
            try:
                token_resp = api.generateToken(refresh_token)
                _log(f"[Login] generateToken OK — jwtToken refreshed")
            except Exception as te:
                _log(f"[Login] generateToken error (non-fatal): {te}")

            # Store auth + feed tokens for WebSocket use
            try:
                self._auth_token = data["data"].get("jwtToken", "")
                self._refresh_token = refresh_token
                self._feed_token = api.getfeedToken() or ""
                _log(f"[Login] Feed token obtained for WebSocket ({'OK' if self._feed_token else 'empty'})")
            except Exception as fe:
                self._auth_token = ""
                self._refresh_token = refresh_token
                self._feed_token = ""
                _log(f"[Login] Feed token unavailable: {fe}")

            with self._lock:
                self._api = api
                self._login_time = datetime.now()
                self._session_generation = generation_target
                self._login_count += 1
                self._auth_state = "AUTHENTICATED"
                self._last_auth_success = self._login_time.isoformat(timespec="seconds")
                self._last_auth_failure = None
                self._last_reauth_reason = reason or self._last_reauth_reason
                self._next_login_eligible_at = 0.0
                self._reauth_attempts = 0
                self._update_connection_status_locked()
            _CIRCUIT.record_success()

            jwt_prefix = str(data["data"].get("jwtToken", ""))[:12] + "..."
            _log(f"[Login] SUCCESS — JWT: {jwt_prefix}")
            _CONNECTION_STATUS["state"] = "connected"
            _CONNECTION_STATUS["message"] = f"Connected as {mask_secret(CLIENT_ID)}"
            _CONNECTION_STATUS["login_time"] = self._login_time.strftime("%H:%M:%S")
            _CONNECTION_STATUS["error"] = None
            _log(f"[BrokerSession] {'REAUTH_SUCCESS' if generation_target > 1 else 'LOGIN_SUCCESS'} generation={self._session_generation} login_count={self._login_count}")
            return self._api

        except Exception as e:
            _log(f"[Login] Exception: {e}")
            _CIRCUIT.record_failure(str(e))
            with self._lock:
                self._auth_state = "AUTH_FAILED"
                self._last_auth_failure = datetime.now().isoformat(timespec="seconds")
                _CONNECTION_STATUS["state"] = "failed"
                _CONNECTION_STATUS["message"] = f"Login exception: {e}"
                _CONNECTION_STATUS["error"] = str(e)
                self._update_connection_status_locked()
            return None

    def report_auth_failure(self, error_or_response, *, source: str = "", operation: str = "") -> str:
        classification = classify_broker_error(error_or_response)
        evidence = self._build_evidence(
            source=source or "unknown",
            operation=operation or "unknown",
            error_or_response=error_or_response,
            classification=classification,
        )
        if classification == "AUTH_INVALID":
            self.request_reauthentication(reason="AUTH_INVALID", evidence=evidence)
        else:
            with self._lock:
                if self._auth_state == "AUTHENTICATED":
                    self._auth_state = "AUTH_UNCONFIRMED"
                self._last_auth_failure = evidence["timestamp"]
                self._update_connection_status_locked()
            _log(
                f"[BrokerSession] PRESERVE generation={self._session_generation} "
                f"classification={classification} operation={evidence['operation']}"
            )
        return classification

    def request_reauthentication(self, *, reason: str, evidence: dict):
        classification = str(reason or evidence.get("classification", "UNKNOWN"))
        with self._cond:
            if classification != "AUTH_INVALID":
                _log(
                    f"[BrokerSession] REAUTH_BLOCKED classification={classification} "
                    f"reason=authentication_not_proven_invalid generation={self._session_generation}"
                )
                return {"action": "preserved", "classification": classification, "message": "Authentication not proven invalid; existing session preserved."}
            if self._login_in_progress or self._reauth_in_progress:
                return {"action": "waiting", "classification": classification, "message": "Reauthentication already in progress."}
            now_ts = time.time()
            delay_index = min(self._reauth_attempts, len(self.REAUTH_BACKOFF) - 1)
            delay_seconds = self.REAUTH_BACKOFF[delay_index]
            earliest = max(self._next_login_eligible_at, float(self._last_attempt or 0.0) + delay_seconds)
            if now_ts < earliest:
                self._next_login_eligible_at = earliest
                _log(
                    f"[BrokerSession] REAUTH_BLOCKED classification={classification} "
                    f"reason=cooldown_active generation={self._session_generation}"
                )
                return {"action": "blocked", "classification": classification, "message": "Reauthentication cooldown active; existing session preserved."}
            self._reauth_attempts += 1
            self._next_login_eligible_at = earliest
            self._auth_state = "AUTH_EXPIRED"
            self._last_reauth_reason = evidence.get("operation") or evidence.get("source") or "AUTH_INVALID"
            self._last_reauth_evidence = dict(evidence)
            self._update_connection_status_locked()
        _log(
            f"[BrokerSession] REAUTH_START old_generation={self._session_generation} "
            f"reason=AUTH_INVALID source={evidence.get('operation') or evidence.get('source')}"
        )
        client = self.ensure_authenticated(
            reason=self._last_reauth_reason,
            consumer=evidence.get("source", "reauth"),
            force_login=True,
        )
        action = "reauthenticated" if client is not None else "failed"
        return {
            "action": action,
            "classification": classification,
            "message": "Reauthentication completed after confirmed invalid token." if client is not None else "Reauthentication failed after confirmed invalid token.",
        }

    def diagnose_reconnect(self, *, source: str = "", operation: str = "BROKER_RECONNECT", error_or_response=None):
        classification = classify_broker_error(error_or_response)
        evidence = self._build_evidence(
            source=source or "manual",
            operation=operation,
            error_or_response=error_or_response,
            classification=classification,
        )
        if classification == "AUTH_INVALID":
            return self.request_reauthentication(reason="AUTH_INVALID", evidence=evidence)
        if self._api is not None and self._login_time is not None:
            _log(
                f"[BrokerSession] REAUTH_BLOCKED classification={classification or 'AUTH_UNCONFIRMED'} "
                f"reason=authentication_not_proven_invalid generation={self._session_generation}"
            )
            return {
                "action": "preserved",
                "classification": classification if classification != "UNKNOWN" else "AUTH_UNCONFIRMED",
                "message": "Authentication preserved; no auth failure confirmed." if classification != "UNKNOWN" else "Authentication check inconclusive; existing session preserved.",
            }
        return {
            "action": "preserved",
            "classification": classification if classification != "UNKNOWN" else "AUTH_UNCONFIRMED",
            "message": "Authentication check inconclusive; existing session preserved.",
        }

    def invalidate(self, *, reason: str = "intentional_shutdown"):
        with self._cond:
            self._api = None
            self._login_time = None
            self._auth_token = ""
            self._refresh_token = ""
            self._feed_token = ""
            self._auth_state = "NOT_STARTED"
            self._last_reauth_reason = reason
            self._login_in_progress = False
            self._reauth_in_progress = False
            self._update_connection_status_locked()
            self._cond.notify_all()
        _CONNECTION_STATUS["state"] = "disconnected"
        _CONNECTION_STATUS["message"] = "Session invalidated"

    def get(self, reason: str = "general", consumer: str = ""):
        return self.ensure_authenticated(reason=reason, consumer=consumer)

_SESSION = _SessionManager()

def get_smart_api_session():
    return _SESSION.get(reason="shared_session", consumer="shared_session")


def get_broker_session_health() -> dict:
    return _SESSION.get_session_health()


def get_websocket_health(symbols: list[str] | None = None) -> dict:
    requested = [str(sym or "").strip() for sym in (symbols or []) if str(sym or "").strip()]
    snapshots = LIVE_FEED.get_subscription_snapshots(requested) if requested else {}
    ages = [snap.get("ws_tick_age") for snap in snapshots.values() if snap.get("ws_tick_age") is not None]
    if ages:
        last_tick_age = min(ages)
    else:
        _age_reader = getattr(LIVE_FEED, "last_tick_age", None)
        if callable(_age_reader):
            last_tick_age = _age_reader()
        else:
            try:
                last_tick_age = float(getattr(LIVE_FEED, "_last_tick_ts", 0.0) or 0.0)
                last_tick_age = (time.time() - last_tick_age) if last_tick_age > 0 else None
            except Exception:
                last_tick_age = None
    connected = bool(LIVE_FEED.is_connected())
    running = bool(LIVE_FEED.is_running())
    fresh = connected and last_tick_age is not None and float(last_tick_age) <= 5.0
    if not running:
        state = "DISCONNECTED"
    elif fresh:
        state = "CONNECTED"
    elif connected:
        state = "STALE"
    else:
        state = "CONNECTING"
    return {
        "state": state,
        "connected": connected,
        "running": running,
        "fresh": fresh,
        "last_tick_age_sec": last_tick_age,
        "symbols": snapshots,
    }


def run_broker_connection_diagnostic() -> list[str]:
    steps = []
    cs = get_connection_status()
    if not cs.get("packages_ok"):
        return ["Packages missing: install smartapi-python and pyotp"]
    steps.append("Packages OK: smartapi-python + pyotp found")
    cred_status = get_broker_credentials_status()
    runtime_creds = refresh_runtime_credentials()
    missing = [name for name, value in (("API_KEY", runtime_creds.get("API_KEY", "")), ("CLIENT_ID", runtime_creds.get("CLIENT_ID", "")), ("PIN", runtime_creds.get("PIN", "")), ("TOTP_SECRET", runtime_creds.get("TOTP_SECRET", ""))) if not value]
    if missing:
        steps.append(f"Broker credentials missing: {', '.join(missing)}")
        steps.append("Save encrypted credentials in the sidebar before testing the connection.")
        return steps
    steps.append(f"Credentials OK: CLIENT_ID={CLIENT_ID}, API_KEY={API_KEY[:4]}**** ({cred_status.get('source', 'unknown')})")
    pre_health = get_broker_session_health()
    steps.append(f"Pre-check auth_state={pre_health.get('auth_state')} generation={pre_health.get('session_generation')} login_count={pre_health.get('login_count')}")
    api = _SESSION.get(reason="connection_test", consumer="DashboardConnectionTest")
    if not api:
        post_health = get_broker_session_health()
        steps.append(f"Broker session unavailable: auth_state={post_health.get('auth_state')} generation={post_health.get('session_generation')} login_count={post_health.get('login_count')}")
        return steps
    post_health = get_broker_session_health()
    steps.append(f"Broker session ready: auth_state={post_health.get('auth_state')} generation={post_health.get('session_generation')} login_count={post_health.get('login_count')}")
    try:
        ltp = get_live_price("NIFTY 50")
        steps.append(f"NIFTY 50 live price probe: {ltp}")
    except Exception as exc:
        classification = _SESSION.report_auth_failure(exc, source="DashboardConnectionTest", operation="ltp_probe")
        steps.append(f"NIFTY 50 live price probe error: {type(exc).__name__}: {exc} [{classification}]")
    steps.append("Refreshing NFO token map for current expiries...")
    try:
        ok_tok = refresh_nfo_tokens(force=True)
        steps.append("NFO token map refreshed" if ok_tok else "NFO token map refresh failed")
    except Exception as refresh_exc:
        steps.append(f"NFO token refresh error: {refresh_exc}")
    final_health = get_broker_session_health()
    steps.append(f"Connection test complete: auth_state={final_health.get('auth_state')} generation={final_health.get('session_generation')} login_count={final_health.get('login_count')}")
    return steps

# ══════════════════════════════════════════════════════════════════════════════
# SAFE API CALL WRAPPER
# ══════════════════════════════════════════════════════════════════════════════
def _is_rate_limit(text: str) -> bool:
    t = (text or "").lower()
    return "exceeding access rate" in t or "access denied" in t or "rate" in t or "429" in t

def _safe_call(fn, *args, max_retries: int = 4, context: str = "", category: str = "GENERAL", **kwargs):
    if _CIRCUIT.is_open():
        retry_after = _CIRCUIT.retry_after()
        if str(category or "").upper() == _HISTORY_REST_CATEGORY:
            _update_history_status(
                state="PAUSED",
                message="History warmup paused by shared REST cooldown",
                in_progress=False,
                paused_until=retry_after,
                last_error="Circuit breaker OPEN",
            )
        return None, "Circuit breaker OPEN"

    last_err = "Unknown"
    for attempt in range(max_retries):
        if attempt > 0:
            backoff = min((2 ** attempt) * 1.5 + random.uniform(0, 1), 20.0)
            _log(f"[Retry {attempt}/{max_retries-1}] {context} — sleeping {backoff:.1f}s")
            time.sleep(backoff)

        try:
            _RATE_LIMITER.acquire()
            result = fn(*args, **kwargs)

            if isinstance(result, dict):
                msg = str(result.get("message", "") or result.get("error", ""))
                if _is_rate_limit(msg):
                    last_err = msg
                    _CIRCUIT.record_failure(msg, endpoint=context or getattr(fn, "__name__", "api_call"), category=category)
                    _RATE_LIMITER.set_rate(0.4)
                    _log(f"[RateLimit] {context}: {msg}")
                    return None, msg or "Rate limited"
                if result.get("status") is False:
                    last_err = result.get("message", "status=False")
                    _SESSION.report_auth_failure(result, source="safe_call", operation=context or getattr(fn, "__name__", "api_call"))
                    _log(f"[APIError] {context}: {last_err}")
                    return None, last_err

            _CIRCUIT.record_success()
            return result, None

        except Exception as e:
            last_err = str(e)
            if _is_rate_limit(last_err):
                _CIRCUIT.record_failure(last_err, endpoint=context or getattr(fn, "__name__", "api_call"), category=category)
                _RATE_LIMITER.set_rate(0.35)
                return None, last_err
            _SESSION.report_auth_failure(e, source="safe_call", operation=context or getattr(fn, "__name__", "api_call"))
            _log(f"[Exception] {context}: {last_err}")
            return None, last_err

    _CIRCUIT.record_failure(last_err, endpoint=context or getattr(fn, "__name__", "api_call"), category=category)
    return None, f"Max retries. Last: {last_err}"

# ══════════════════════════════════════════════════════════════════════════════
# TOKEN MANAGEMENT
# ══════════════════════════════════════════════════════════════════════════════
def download_and_filter_tokens():
    url = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
    try:
        response = requests.get(url, timeout=30)
        response.raise_for_status()
        all_scrips = response.json()
        nse_data, nfo_data = {}, {}
        for scrip in all_scrips:
            exch    = scrip.get("exch_seg", "")
            tsymbol = scrip.get("symbol", "").upper()
            name    = scrip.get("name", "").upper()
            token   = scrip.get("token")
            if exch == "NSE" and "-EQ" in tsymbol:
                info = {"token": token, "tradingsymbol": tsymbol, "exch": "NSE"}
                if name:
                    nse_data[name] = info
                nse_data[tsymbol.replace("-EQ", "")] = info
            elif exch == "NFO":
                nfo_data[tsymbol] = {"token": token, "tradingsymbol": tsymbol, "exch": "NFO"}
        with open(TOKEN_MAP_FILE, "w") as f:
            json.dump(nse_data, f)
        with open(NFO_TOKEN_MAP_FILE, "w") as f:
            json.dump(nfo_data, f)
        _log(f"Tokens refreshed: {len(nse_data)} NSE, {len(nfo_data)} NFO")
        return nse_data, nfo_data
    except Exception as e:
        _log(f"Token download error: {e}")
        return {}, {}

# ── In-memory token cache ────────────────────────────────────────────────────
# Avoids reading the 5MB+ JSON file from disk on every price lookup.
# Invalidated when refresh_nfo_tokens() is called.
_TOKEN_CACHE_LOCK = threading.Lock()
_TOKEN_CACHE: dict = {"nse": {}, "nfo": {}, "ready": False}

def load_tokens():
    """Return (nse_data, nfo_data) from in-memory cache. Loads from disk once."""
    global _TOKEN_CACHE
    with _TOKEN_CACHE_LOCK:
        if _TOKEN_CACHE["ready"]:
            return _TOKEN_CACHE["nse"], _TOKEN_CACHE["nfo"]
    # Not cached yet — load from disk
    nse_data, nfo_data = {}, {}
    try:
        if os.path.exists(TOKEN_MAP_FILE):
            with open(TOKEN_MAP_FILE) as f:
                nse_data = json.load(f)
        if os.path.exists(NFO_TOKEN_MAP_FILE):
            with open(NFO_TOKEN_MAP_FILE) as f:
                nfo_data = json.load(f)
    except Exception as e:
        _log(f"Token map load error: {e}")
    if not nse_data and not nfo_data:
        nse_data, nfo_data = download_and_filter_tokens()
    with _TOKEN_CACHE_LOCK:
        _TOKEN_CACHE = {"nse": nse_data, "nfo": nfo_data, "ready": True}
    return nse_data, nfo_data

def _invalidate_token_cache():
    """Called after a token refresh so load_tokens() re-reads from disk."""
    global _TOKEN_CACHE
    with _TOKEN_CACHE_LOCK:
        _TOKEN_CACHE = {"nse": {}, "nfo": {}, "ready": False}

def resolve_symbol_info(symbol_name: str):
    symbol_name = (symbol_name or "").upper().strip()
    if symbol_name in MAJOR_INDICES:
        return MAJOR_INDICES[symbol_name]
    nse_data, nfo_data = load_tokens()
    return nse_data.get(symbol_name) or nfo_data.get(symbol_name)

def get_all_symbols():
    nse_data, _ = load_tokens()
    stocks = sorted(k for k in nse_data if not k.isdigit() and " " not in k)
    return list(MAJOR_INDICES.keys()) + stocks

def get_nfo_dropdown_data(underlying: str = "NIFTY", future_only: bool = True) -> dict:
    """Return expiries and strikes for an underlying. With future_only=True (default)
    any expiry whose date is strictly before today is excluded.

    v96c FIX: Auto-refreshes the token file once per day when the file is from
    a previous calendar day. Weekly expiry contracts (e.g. 07JUL, 14JUL, 21JUL)
    only appear in Angel One's scrip master a few days before they go live, so a
    file downloaded last week won't have this week's contracts. The daily refresh
    runs once per session via TOKEN_REFRESH_COOLDOWN (30-min gate), so it costs
    one download per day on first call, never on subsequent calls.
    """
    # v96c: Daily staleness check — refresh if file is from a previous day
    try:
        import os as _os
        _nfo_path = _os.path.join(_os.path.dirname(__file__), "nfo_tokens.json")
        if _os.path.exists(_nfo_path):
            _file_age_days = (time.time() - _os.path.getmtime(_nfo_path)) / 86400
            if _file_age_days >= 1.0:
                _log(f"[NFO] Token file is {_file_age_days:.1f} days old — auto-refreshing for weekly expiries")
                refresh_nfo_tokens()   # respects 30-min cooldown gate internally
    except Exception:
        pass
    _, nfo_data = load_tokens()
    if not nfo_data:
        return {"expiries": [], "strikes": []}

    today    = date.today()
    expiries: dict = {}   # expiry_str → date
    strikes:  set  = set()

    pattern = re.compile(rf"^{underlying}(\d{{2}})([A-Z]{{3}})(\d{{2}})(\d+)(CE|PE)$")
    _MONTHS = {"JAN":1,"FEB":2,"MAR":3,"APR":4,"MAY":5,"JUN":6,
               "JUL":7,"AUG":8,"SEP":9,"OCT":10,"NOV":11,"DEC":12}

    for sym in nfo_data:
        m = pattern.match(sym)
        if not m:
            continue
        dd, mon, yy, strike_s = m.group(1), m.group(2), m.group(3), m.group(4)
        exp_str = dd + mon + yy
        strikes.add(int(strike_s))

        if exp_str in expiries:
            continue
        try:
            exp_date = date(2000 + int(yy), _MONTHS[mon], int(dd))
        except (KeyError, ValueError):
            expiries[exp_str] = datetime.max.date()
            continue

        if future_only and exp_date < today:
            continue
        expiries[exp_str] = exp_date

    sorted_expiries = sorted(expiries, key=lambda s: expiries[s])
    return {"expiries": sorted_expiries, "strikes": sorted(strikes)}


_TOKEN_REFRESH_LOCK   = threading.Lock()
_LAST_TOKEN_REFRESH   = [0.0]   # timestamp of last successful refresh
TOKEN_REFRESH_COOLDOWN = 1800   # seconds (30 min) — prevents mid-session spam

def refresh_nfo_tokens(force: bool = False) -> bool:
    """
    Download the latest Angel One scrip master and rebuild nfo_tokens.json.

    force=False (default): enforces 30-minute cooldown between downloads.
                           If the file was refreshed recently, skips silently.
    force=True:            called from the manual "Refresh Token Map" button — 
                           always downloads regardless of cooldown.

    Rate-limiting prevents the scenario where an ATM shift to a new strike
    triggers a 5-10 second download multiple times per session.
    """
    import time as _t
    _now = _t.time()
    if not force and (_now - _LAST_TOKEN_REFRESH[0]) < TOKEN_REFRESH_COOLDOWN:
        _remaining = (TOKEN_REFRESH_COOLDOWN - (_now - _LAST_TOKEN_REFRESH[0])) / 60
        _log(f"[TokenRefresh] Skipped — last refresh {(_now-_LAST_TOKEN_REFRESH[0])/60:.0f}m ago "
             f"(cooldown {_remaining:.0f}m remaining)")
        return True   # token map is recent enough

    # Also skip if the file on disk is from today and less than 30 minutes old
    if not force and os.path.exists(NFO_TOKEN_MAP_FILE):
        _age = _now - os.path.getmtime(NFO_TOKEN_MAP_FILE)
        if _age < TOKEN_REFRESH_COOLDOWN:
            _log(f"[TokenRefresh] Skipped — nfo_tokens.json is {_age/60:.0f}m old (< 30m)")
            _LAST_TOKEN_REFRESH[0] = _now - _age  # sync internal counter
            return True

    _log("[TokenRefresh] Downloading latest scrip master...")
    nse_data, nfo_data = download_and_filter_tokens()
    _log(f"[TokenRefresh] Done: {len(nse_data)} NSE, {len(nfo_data)} NFO symbols.")
    if nse_data or nfo_data:
        import time as _t2
        _LAST_TOKEN_REFRESH[0] = _t2.time()
        _invalidate_token_cache()   # force reload from fresh file next access
    return bool(nfo_data)

# ══════════════════════════════════════════════════════════════════════════════
# LIVE PRICE  — fixed getMarketData signature
# ══════════════════════════════════════════════════════════════════════════════
def _is_live_val(v) -> bool:
    """True if v is a usable float price (not an error string)."""
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False


def get_live_price(symbol_name: str) -> object:
    """
    Returns float LTP on success, or an error string.
    Primary: ltpData()
    Fallback: getMarketData(mode, {exch: [token]})  ← correct signature
    """
    if not symbol_name:
        return "Error: missing symbol"

    symbol_name = str(symbol_name).upper().strip()

    if not SMARTAPI_AVAILABLE:
        return "Error: SmartApi not installed — run: pip install smartapi-python pyotp"

    info = resolve_symbol_info(symbol_name)
    if not info:
        return f"Error: '{symbol_name}' not found in token map"

    api = _SESSION.get()
    if not api:
        cs = _CONNECTION_STATUS
        return f"Offline — {cs.get('message', 'not connected')}"

    # ── Primary: ltpData ──────────────────────────────────────────────────────
    result, err = _safe_call(
        api.ltpData,
        info["exch"], info["tradingsymbol"], info["token"],
        context=f"ltpData:{symbol_name}",
    )
    if not err and result and result.get("data"):
        ltp = result["data"].get("ltp")
        if ltp is not None:
            try:
                return float(ltp)
            except (TypeError, ValueError):
                pass

    # ── Fallback: getMarketData with CORRECT signature ─────────────────────────
    # Signature: getMarketData(mode, exchangeTokens_dict)
    # exchangeTokens_dict = {"NSE": ["token1", "token2"], "BSE": [...]}
    try:
        exchange_tokens = {info["exch"]: [info["token"]]}
        mkt_result, mkt_err = _safe_call(
            api.getMarketData,
            "FULL",
            exchange_tokens,
            context=f"getMarketData:{symbol_name}",
        )
        if not mkt_err and mkt_result and mkt_result.get("data"):
            fetched = mkt_result["data"].get("fetched", [])
            if fetched and isinstance(fetched, list):
                ltp = fetched[0].get("ltp")
                if ltp is not None:
                    _log(f"[LivePrice] {symbol_name} via getMarketData: {ltp}")
                    return float(ltp)
    except Exception as fe:
        _log(f"[LivePrice] getMarketData fallback error for {symbol_name}: {fe}")

    diag = f"Error: ltpData → {err or 'no data'}"
    _log(f"[LivePrice] {symbol_name}: {diag}")
    return diag

# ══════════════════════════════════════════════════════════════════════════════
# HISTORICAL DATA  — chunked to respect Angel One per-request limits
# ══════════════════════════════════════════════════════════════════════════════
_LIVE_PRICE_REST_LOCK = threading.Lock()
_LIVE_PRICE_REST_STATE: dict[str, float] = {}


def _rest_fallback_allowed(symbol: str, min_interval_sec: float) -> bool:
    now_ts = time.time()
    sym = str(symbol or "").upper().strip()
    with _LIVE_PRICE_REST_LOCK:
        last_ts = float(_LIVE_PRICE_REST_STATE.get(sym, 0.0) or 0.0)
        if last_ts and (now_ts - last_ts) < float(min_interval_sec):
            return False
        _LIVE_PRICE_REST_STATE[sym] = now_ts
        return True


def resolve_live_price(
    symbol: str,
    *,
    max_ws_age_sec: float = 10.0,
    allow_rest_fallback: bool = True,
    rest_min_interval_sec: float = 5.0,
    allow_db_stale: bool = True,
) -> dict:
    sym = str(symbol or "").strip().upper()
    result = {
        "symbol": sym,
        "price": None,
        "source": "FAIL",
        "tick_ts": None,
        "age_sec": None,
        "is_fresh": False,
        "rest_attempted": False,
        "rest_throttled": False,
    }
    if not sym:
        return result

    try:
        ws_price = LIVE_FEED.get_fresh_price(sym, max_age_seconds=max_ws_age_sec)
        if ws_price is not None and float(ws_price) > 0:
            age_sec = float(LIVE_FEED.get_price_age(sym))
            result.update(
                price=float(ws_price),
                source="WS",
                age_sec=age_sec,
                is_fresh=True,
                tick_ts=datetime.now() - timedelta(seconds=age_sec),
            )
            return result
    except Exception as exc:
        _log(f"[LivePriceResolve] symbol={sym} source=WS error={exc}")

    try:
        from market_cache import get_market_cache

        mc = get_market_cache()
        if sym in ("NIFTY", "NIFTY 50"):
            spot_price = float(mc.get("spot_price", 0) or 0)
            spot_age = float(mc.get("spot_age_secs", 999.0) or 999.0)
            if spot_price > 0 and spot_age <= max_ws_age_sec:
                result.update(
                    price=spot_price,
                    source=str(mc.get("spot_source", "MARKET_CACHE")),
                    age_sec=spot_age,
                    is_fresh=True,
                    tick_ts=datetime.now() - timedelta(seconds=spot_age),
                )
                return result

        alert_price, alert_source = mc.get_alert_price(sym)
        if alert_price and float(alert_price) > 0:
            age_sec = None
            if LIVE_FEED.get_price(sym) is not None:
                age_sec = float(LIVE_FEED.get_price_age(sym))
            result.update(
                price=float(alert_price),
                source=str(alert_source or "MARKET_CACHE"),
                age_sec=age_sec,
                is_fresh=bool(age_sec is None or age_sec <= max_ws_age_sec),
                tick_ts=(datetime.now() - timedelta(seconds=age_sec)) if age_sec is not None else None,
            )
            if result["is_fresh"]:
                return result

        ce_target = str(mc.get("ce_target", "") or "").upper()
        pe_target = str(mc.get("pe_target", "") or "").upper()
        if sym == ce_target:
            ce_price = float(mc.get("ce_ltp", 0) or 0)
            if ce_price > 0:
                age_sec = float(LIVE_FEED.get_price_age(sym)) if LIVE_FEED.get_price(sym) is not None else None
                result.update(
                    price=ce_price,
                    source=str(mc.get("ce_src", "MARKET_CACHE")),
                    age_sec=age_sec,
                    is_fresh=bool(age_sec is None or age_sec <= max_ws_age_sec),
                    tick_ts=(datetime.now() - timedelta(seconds=age_sec)) if age_sec is not None else None,
                )
                if result["is_fresh"]:
                    return result
        if sym == pe_target:
            pe_price = float(mc.get("pe_ltp", 0) or 0)
            if pe_price > 0:
                age_sec = float(LIVE_FEED.get_price_age(sym)) if LIVE_FEED.get_price(sym) is not None else None
                result.update(
                    price=pe_price,
                    source=str(mc.get("pe_src", "MARKET_CACHE")),
                    age_sec=age_sec,
                    is_fresh=bool(age_sec is None or age_sec <= max_ws_age_sec),
                    tick_ts=(datetime.now() - timedelta(seconds=age_sec)) if age_sec is not None else None,
                )
                if result["is_fresh"]:
                    return result
    except Exception as exc:
        _log(f"[LivePriceResolve] symbol={sym} source=MARKET_CACHE error={exc}")

    if allow_rest_fallback:
        if _rest_fallback_allowed(sym, rest_min_interval_sec):
            result["rest_attempted"] = True
            rest_price = get_live_price(sym)
            if _is_live_val(rest_price):
                result.update(
                    price=float(rest_price),
                    source="REST",
                    age_sec=0.0,
                    is_fresh=True,
                    tick_ts=datetime.now(),
                )
                return result
        else:
            result["rest_throttled"] = True

    if allow_db_stale:
        df = get_data_from_db(sym, timeframe_key="5m")
        if df is not None and not df.empty:
            latest_ts = df.index[-1]
            age_sec = _candle_age_seconds(latest_ts)
            result.update(
                price=float(df["close"].iloc[-1]),
                source="DB_STALE",
                age_sec=age_sec,
                is_fresh=False,
                tick_ts=latest_ts.to_pydatetime() if hasattr(latest_ts, "to_pydatetime") else latest_ts,
            )
            return result

    return result

_CHUNK_DAYS = {
    "1m": 1, "3m": 3, "5m": 5,
    "10m": 10, "15m": 10, "30m": 15,
    "1H": 30, "1D": 365,
}

def _chunked_candle_fetch(api, info: dict, tf_key: str, total_days: int,
                           max_empty_chunks: int = 2) -> pd.DataFrame:
    """
    max_empty_chunks: stop walking back in time once this many consecutive
    empty API responses are received. Weekly options only exist since their
    listing date — continuing past that wastes API calls and triggers rate limits.
    """
    chunk_size     = _CHUNK_DAYS.get(tf_key, 5)
    now            = datetime.now()
    all_frames     = []
    cursor         = now
    days_remaining = total_days
    consecutive_empty = 0   # consecutive empty chunks counter

    while days_remaining > 0:
        this_chunk = min(chunk_size, days_remaining)
        from_dt    = cursor - timedelta(days=this_chunk)

        to_s   = cursor.strftime("%Y-%m-%d 15:30") if cursor.hour >= 15 else cursor.strftime("%Y-%m-%d %H:%M")
        from_s = from_dt.strftime("%Y-%m-%d 09:15")

        params = {
            "exchange":    info["exch"],
            "symboltoken": info["token"],
            "interval":    TIMEFRAME_MAP[tf_key],
            "fromdate":    from_s,
            "todate":      to_s,
        }
        ctx = f"candle:{info.get('tradingsymbol','')}[{tf_key}] {from_s}→{to_s}"
        with _HISTORY_REQUEST_LOCK:
            result, err = _safe_call(
                api.getCandleData,
                params,
                context=ctx,
                category=_HISTORY_REST_CATEGORY,
                max_retries=2,
            )

        if not err and result and result.get("data"):
            chunk_df = pd.DataFrame(
                result["data"],
                columns=["timestamp", "open", "high", "low", "close", "volume"],
            )
            chunk_df["timestamp"] = pd.to_datetime(chunk_df["timestamp"])
            all_frames.append(chunk_df)
            _log(f"[History] {ctx} — got {len(chunk_df)} candles")
            consecutive_empty = 0   # reset on success
        else:
            _log(f"[History] {ctx} — {err or 'empty response'}")
            consecutive_empty += 1
            # Stop early — option contracts don't have data before their listing date
            if consecutive_empty >= max_empty_chunks:
                _log(f"[History] {info.get('tradingsymbol','')} — "
                     f"{consecutive_empty} consecutive empty chunks, stopping early")
                break

        cursor         = from_dt - timedelta(minutes=1)
        days_remaining -= this_chunk
        if days_remaining > 0:
            time.sleep(0.6)

    if not all_frames:
        return pd.DataFrame()

    merged = pd.concat(all_frames, ignore_index=True)
    merged.drop_duplicates(subset=["timestamp"], inplace=True)
    merged.sort_values("timestamp", inplace=True)
    merged.set_index("timestamp", inplace=True)
    return merged

def get_historical_data(symbol_name: str, timeframe: str = "5m", days: int = 30) -> pd.DataFrame:
    info   = resolve_symbol_info(symbol_name)
    tf_key = timeframe if timeframe in TIMEFRAME_MAP else "5m"
    api    = _SESSION.get()
    if not info or not api:
        return pd.DataFrame()
    return _chunked_candle_fetch(api, info, tf_key, days)


def _warmup_days_from_rows(timeframe_key: str, minimum_rows: int) -> int:
    rows = max(int(minimum_rows or 0), _STARTUP_WARMUP_ROWS_REQUIRED + _STARTUP_WARMUP_ROWS_BUFFER)
    candles_per_day = {
        "1m": 375,
        "3m": 125,
        "5m": 75,
        "10m": 38,
        "15m": 25,
        "30m": 13,
        "1H": 7,
        "1D": 1,
    }.get(str(timeframe_key or "5m"), 75)
    return max(1, int((rows + max(candles_per_day - 1, 0)) // candles_per_day))


def _ensure_startup_warmup_worker() -> None:
    global _STARTUP_WARMUP_WORKER
    with _STARTUP_WARMUP_LOCK:
        if _STARTUP_WARMUP_WORKER is not None and _STARTUP_WARMUP_WORKER.is_alive():
            return
        _STARTUP_WARMUP_WORKER = threading.Thread(
            target=_startup_warmup_worker_loop,
            name="startup_history_warmup",
            daemon=True,
        )
        _STARTUP_WARMUP_WORKER.start()


def request_history_warmup(
    symbol_name: str,
    *,
    timeframe_key: str = "5m",
    priority: int = 100,
    minimum_rows: int = _STARTUP_WARMUP_ROWS_REQUIRED + _STARTUP_WARMUP_ROWS_BUFFER,
    source: str = "startup",
) -> dict:
    symbol = str(symbol_name or "").strip()
    tf_key = str(timeframe_key or "5m").strip() or "5m"
    if not symbol:
        return {"status": "INVALID", "message": "symbol required"}
    _ensure_startup_warmup_worker()
    key = (symbol.upper(), tf_key)
    with _STARTUP_WARMUP_LOCK:
        existing = dict(_STARTUP_WARMUP_TASKS.get(key, {}))
        if existing and existing.get("status") in {"QUEUED", "RUNNING", "READY"}:
            return existing
        payload = {
            "symbol": symbol,
            "timeframe_key": tf_key,
            "priority": int(priority),
            "minimum_rows": int(minimum_rows),
            "days": _warmup_days_from_rows(tf_key, minimum_rows),
            "source": str(source or "startup"),
            "status": "QUEUED",
            "requested_at": datetime.now().isoformat(timespec="seconds"),
            "message": "Warmup queued",
        }
        _STARTUP_WARMUP_TASKS[key] = dict(payload)
        _STARTUP_WARMUP_QUEUE.put((int(priority), next(_STARTUP_WARMUP_SEQ), key))
    _update_history_status(
        state="WARMING",
        message=f"Queued history warmup for {symbol} [{tf_key}]",
        in_progress=True,
    )
    return dict(payload)


def get_history_warmup_status(symbol_name: str, timeframe_key: str = "5m") -> dict:
    key = (str(symbol_name or "").strip().upper(), str(timeframe_key or "5m").strip() or "5m")
    with _STARTUP_WARMUP_LOCK:
        return dict(_STARTUP_WARMUP_TASKS.get(key, {}))


def wait_for_history_warmup(symbol_name: str, timeframe_key: str = "5m", timeout_sec: float = 60.0) -> dict:
    deadline = time.time() + max(float(timeout_sec or 0.0), 0.0)
    while time.time() <= deadline:
        status = get_history_warmup_status(symbol_name, timeframe_key)
        if status.get("status") in {"READY", "FAILED", "INVALID"}:
            return status
        time.sleep(0.25)
    status = get_history_warmup_status(symbol_name, timeframe_key)
    if status:
        return status
    return {"status": "TIMEOUT", "message": "Warmup timed out"}


def _startup_warmup_worker_loop() -> None:
    global _STARTUP_WARMUP_ACTIVE, _STARTUP_WARMUP_MAX_CONCURRENCY
    while True:
        priority, _, key = _STARTUP_WARMUP_QUEUE.get()
        with _STARTUP_WARMUP_LOCK:
            state = dict(_STARTUP_WARMUP_TASKS.get(key, {}))
            if not state or state.get("status") not in {"QUEUED", "RETRY"}:
                continue
            _STARTUP_WARMUP_ACTIVE += 1
            _STARTUP_WARMUP_MAX_CONCURRENCY = max(_STARTUP_WARMUP_MAX_CONCURRENCY, _STARTUP_WARMUP_ACTIVE)
            state["status"] = "RUNNING"
            state["started_at"] = datetime.now().isoformat(timespec="seconds")
            _STARTUP_WARMUP_TASKS[key] = dict(state)
        symbol = state.get("symbol")
        tf_key = state.get("timeframe_key", "5m")
        phase_label = "NIFTY_WARMUP" if str(symbol).upper() in {"NIFTY", "NIFTY 50"} else ("CE_WARMUP" if str(symbol).upper().endswith("CE") else ("PE_WARMUP" if str(symbol).upper().endswith("PE") else "HISTORY_WARMUP"))
        mark_startup_phase(phase_label, in_progress=True, message=f"{symbol} [{tf_key}] warmup")
        _update_history_status(
            state="WARMING",
            message=f"Running history warmup for {symbol} [{tf_key}]",
            in_progress=True,
        )
        ok = False
        msg = ""
        try:
            ok, msg = fetch_and_save_historical_data(symbol, timeframe_key=tf_key, days=int(state.get("days", 1)))
        except Exception as exc:
            ok = False
            msg = f"{type(exc).__name__}: {exc}"
        with _STARTUP_WARMUP_LOCK:
            _STARTUP_WARMUP_ACTIVE = max(0, _STARTUP_WARMUP_ACTIVE - 1)
            latest = dict(_STARTUP_WARMUP_TASKS.get(key, {}))
            latest["completed_at"] = datetime.now().isoformat(timespec="seconds")
            latest["message"] = str(msg or "")
            latest["status"] = "READY" if ok else "FAILED"
            _STARTUP_WARMUP_TASKS[key] = latest
        if ok:
            _update_history_status(
                state="READY",
                message=f"History warmup ready for {symbol} [{tf_key}]",
                in_progress=False,
                paused_until=None,
                last_error=None,
            )
        else:
            _update_history_status(
                state="PAUSED" if _is_rate_limit(str(msg or "")) else "FAILED",
                message=f"History warmup failed for {symbol} [{tf_key}]",
                in_progress=False,
                paused_until=_CIRCUIT.retry_after(),
                last_error=str(msg or ""),
            )

def fetch_and_save_historical_data(
    symbol_name: str,
    timeframe_key: str = "1D",
    days: int = 30,
    max_retries: int = 3,
    backoff_factor: float = 1.5,
    smartApi_session=None,
):
    info = resolve_symbol_info(symbol_name)
    if not info:
        return False, f"Symbol '{symbol_name}' not found."
    if timeframe_key not in TIMEFRAME_MAP:
        return False, f"Unsupported timeframe '{timeframe_key}'. Valid: {list(TIMEFRAME_MAP)}"
    if _CIRCUIT.is_open():
        return False, "Circuit breaker open — broker API paused."

    api = smartApi_session or _SESSION.get()
    if not api:
        cs = _CONNECTION_STATUS
        return False, f"Not connected: {cs.get('message', 'offline')}"

    sym_lock = _get_symbol_lock(info.get("token", ""))
    with sym_lock:
        incoming_df = _chunked_candle_fetch(api, info, timeframe_key, days)
        existing_df = _RAW_GET_DATA_FROM_DB(symbol_name, timeframe_key=timeframe_key)
        coverage = _classify_history_fetch_coverage(incoming_df, timeframe_key)
        merged_df = _merge_candle_frames(existing_df, incoming_df)
        existing_latest = existing_df.index[-1] if existing_df is not None and not existing_df.empty else None
        incoming_latest = incoming_df.index[-1] if incoming_df is not None and not incoming_df.empty else None
        merged_latest = merged_df.index[-1] if merged_df is not None and not merged_df.empty else None

        if existing_latest is not None and incoming_latest is not None and incoming_latest < existing_latest:
            _log(
                f"[CacheRegressionGuard] symbol={symbol_name.upper()} tf={timeframe_key} "
                f"existing_latest={existing_latest} incoming_latest={incoming_latest} action=REJECTED"
            )

        if merged_df is None or merged_df.empty:
            return False, f"No data returned for {symbol_name} [{timeframe_key}] (coverage=EMPTY)."

        _write_history_table(symbol_name, info, timeframe_key, merged_df)

    if coverage == "EMPTY":
        return False, f"No data returned for {symbol_name} [{timeframe_key}] (coverage=EMPTY)."
    if coverage == "OLD_ONLY_COVERAGE" and is_market_hours():
        return True, (
            f"Preserved fresher cache for {symbol_name} [{timeframe_key}] "
            f"(incoming coverage=OLD_ONLY_COVERAGE, latest={merged_latest})."
        )
    return True, (
        f"Saved {len(merged_df)} rows for {symbol_name} [{timeframe_key}] "
        f"(coverage={coverage}, latest={merged_latest})."
    )

def bulk_fetch_all_timeframes(symbol_name: str, timeframes=("3m", "5m", "15m")):
    api     = _SESSION.get()
    results = {}
    for tf in timeframes:
        if _CIRCUIT.is_open():
            results[tf] = {"success": False, "msg": "Circuit breaker open"}
            continue
        success, msg = fetch_and_save_historical_data(symbol_name, timeframe_key=tf, days=10, smartApi_session=api, max_retries=2)
        results[tf]  = {"success": success, "msg": msg}
        time.sleep(2.0 + random.uniform(0, 0.4))
    return results

def get_data_from_db(symbol_name: str, timeframe_key: str = "1D") -> pd.DataFrame:
    info = resolve_symbol_info(symbol_name)
    if not info:
        return pd.DataFrame()
    try:
        conn       = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
        table_name = f"history_{info['token']}_{timeframe_key}"
        df         = pd.read_sql(f'SELECT timestamp, open, high, low, close, volume FROM "{table_name}"', conn)
        conn.close()
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        df.set_index("timestamp", inplace=True)
        return df
    except Exception:
        return pd.DataFrame()


_RAW_FETCH_AND_SAVE_HISTORICAL_DATA = fetch_and_save_historical_data
_RAW_GET_DATA_FROM_DB = get_data_from_db


def get_data_from_db(symbol_name: str, timeframe_key: str = "1D") -> pd.DataFrame:
    info = resolve_symbol_info(symbol_name)
    if not info:
        return pd.DataFrame()
    table_name = f"history_{info['token']}_{timeframe_key}"
    conn = None
    try:
        conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
        df = pd.read_sql(f'SELECT timestamp, open, high, low, close, volume FROM "{table_name}"', conn)
        return _normalize_candle_df(df)
    except Exception as exc:
        _log(f"[DBRead] symbol={symbol_name.upper()} tf={timeframe_key} table={table_name} error={exc}")
        return pd.DataFrame()
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def fetch_and_save_historical_data(
    symbol_name: str,
    timeframe_key: str = "1D",
    days: int = 30,
    max_retries: int = 3,
    backoff_factor: float = 1.5,
    smartApi_session=None,
):
    ok, msg = _RAW_FETCH_AND_SAVE_HISTORICAL_DATA(
        symbol_name,
        timeframe_key=timeframe_key,
        days=days,
        max_retries=max_retries,
        backoff_factor=backoff_factor,
        smartApi_session=smartApi_session,
    )
    if not ok:
        return ok, msg

    verified = get_data_from_db(symbol_name, timeframe_key=timeframe_key)
    latest_ts = verified.index[-1] if not verified.empty else None
    coverage = _classify_history_fetch_coverage(verified, timeframe_key)
    _log(
        f"[HistoryFetch] symbol={str(symbol_name).upper()} tf={timeframe_key} "
        f"rows={len(verified)} latest={latest_ts} coverage={coverage} result={msg}"
    )
    snapshot = _publish_candle_snapshot(
        symbol_name,
        timeframe_key,
        verified,
        source="history_fetch",
        status="HEALTHY" if coverage in {"COMPLETE_CURRENT_COVERAGE", "PARTIAL_COVERAGE"} else "CACHE_PUBLICATION_FAILED",
        recovery_status="IDLE",
        verify_latest=latest_ts,
    )
    _log(
        f"[CacheVerify] symbol={snapshot.get('symbol')} tf={snapshot.get('timeframe')} "
        f"latest={snapshot.get('latest_candle_ts')} candle_generation={snapshot.get('candle_generation', snapshot.get('generation'))} "
        f"tick_generation={snapshot.get('tick_generation')}"
    )
    return ok, msg

# ══════════════════════════════════════════════════════════════════════════════
# LIVE ALERT STATE (SQLite)  — load_open_live_alerts filters to today
# ══════════════════════════════════════════════════════════════════════════════
# ── Market Hours Constants ────────────────────────────────────────────────────
MARKET_OPEN_TIME   = (9,  15)   # 09:15 IST
MARKET_CLOSE_TIME  = (15, 30)   # 15:30 IST
FORCE_EXIT_TIME    = (15, 25)   # 15:25 IST — all positions force-closed (was 15:15)
ALERT_CUTOFF_TIME  = (15, 15)   # 15:15 IST — no new alerts after this (was 15:00)
# Rule: trade entered at 15:15 → Guardian force-exits by 15:25 (10-min window)


def is_market_hours() -> bool:
    """True if current IST time is within trading session (09:15–15:30 weekdays)."""
    from datetime import datetime, timezone, timedelta
    ist = datetime.now(timezone(timedelta(hours=5, minutes=30)))
    if ist.weekday() >= 5:
        return False
    h, m = ist.hour, ist.minute
    after_open  = (h > MARKET_OPEN_TIME[0]  or
                   (h == MARKET_OPEN_TIME[0]  and m >= MARKET_OPEN_TIME[1]))
    before_close = (h < MARKET_CLOSE_TIME[0] or
                    (h == MARKET_CLOSE_TIME[0] and m <= MARKET_CLOSE_TIME[1]))
    return after_open and before_close


def is_alert_registration_allowed() -> bool:
    """New alerts allowed only between 09:15 and 15:15 (ALERT_CUTOFF_TIME)."""
    from datetime import datetime, timezone, timedelta
    ist = datetime.now(timezone(timedelta(hours=5, minutes=30)))
    if ist.weekday() >= 5:
        return False
    h, m = ist.hour, ist.minute
    after_open   = (h > MARKET_OPEN_TIME[0] or
                    (h == MARKET_OPEN_TIME[0] and m >= MARKET_OPEN_TIME[1]))
    before_cutoff = (h < ALERT_CUTOFF_TIME[0] or
                     (h == ALERT_CUTOFF_TIME[0] and m <= ALERT_CUTOFF_TIME[1]))
    return after_open and before_cutoff


def is_force_exit_time() -> bool:
    """True from 15:15 onwards — all open positions must be closed."""
    from datetime import datetime, timezone, timedelta
    ist = datetime.now(timezone(timedelta(hours=5, minutes=30)))
    if ist.weekday() >= 5:
        return False
    h, m = ist.hour, ist.minute
    return (h > FORCE_EXIT_TIME[0] or
            (h == FORCE_EXIT_TIME[0] and m >= FORCE_EXIT_TIME[1]))


def _ensure_trade_history_table():
    """Persistent storage for ALL closed trades across sessions."""
    conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS trade_history (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            uuid            TEXT,
            contract        TEXT NOT NULL,
            strategy        TEXT,
            signal          TEXT,
            entry_price     REAL,
            exit_price      REAL,
            stop_loss       REAL,
            target          REAL,
            profit_pct      REAL,
            profit_inr      REAL,
            status          TEXT DEFAULT 'CLOSED',
            exit_reason     TEXT,
            entry_time      TEXT,
            exit_time       TEXT,
            trade_date      TEXT,
            bull_score      INTEGER,
            confidence      INTEGER,
            conf_tier       TEXT,
            -- Guardian analytics columns
            guardian_action TEXT,          -- SL_HIT / TARGET / MANUAL / GUARDIAN_EXIT / PARTIAL_EXIT / FORCE_EXIT
            sl_hit_price    REAL,          -- actual SL strike price (0 if not SL exit)
            sl_saved_pct    REAL,          -- how much % Guardian saved vs waiting for full SL
            sl_saved_inr    REAL,          -- ₹ saved vs waiting for SL
            health_at_exit  INTEGER,       -- Guardian health score at exit (0–100)
            survival_at_exit INTEGER,      -- Survival score at exit (0–100)
            lots            INTEGER DEFAULT 1,
            lot_size        INTEGER DEFAULT 65
        )""")
    # Migrate older databases that don't have Guardian columns
    _existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(trade_history)")}
    for _col, _typ in [
        ("uuid", "TEXT"), ("contract", "TEXT"), ("side", "TEXT"),
        ("entry_time", "TEXT"), ("exit_time", "TEXT"), ("exit_reason", "TEXT"),
        ("profit_inr", "REAL"),
        ("guardian_action", "TEXT"), ("sl_hit_price", "REAL"), ("sl_saved_pct", "REAL"),
        ("sl_saved_inr", "REAL"), ("health_at_exit", "INTEGER"),
        ("survival_at_exit", "INTEGER"), ("lots", "INTEGER"), ("lot_size", "INTEGER"),
    ]:
        if _col not in _existing_cols:
            try:
                conn.execute(f"ALTER TABLE trade_history ADD COLUMN {_col} {_typ}")
            except Exception:
                pass
    conn.commit()
    conn.close()


def save_closed_trade(alert: dict, exit_reason: str, pnl_pct: float, pnl_inr: float) -> None:
    """Persist a closed trade to trade_history table for cross-session recall."""
    try:
        _ensure_trade_history_table()
        conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
        # Determine Guardian action type from exit reason
        _er = (exit_reason or "").upper()
        _ga = ("SL_HIT"       if "SL HIT" in _er or "SL=" in _er else
               "FORCE_EXIT"   if "FORCE EXIT" in _er or "3:15" in _er else
               "PARTIAL_EXIT" if "PARTIAL" in _er else
               "TARGET_HIT"   if "TARGET" in _er else
               "GUARDIAN_EXIT" if "GUARDIAN" in _er or "DECAY" in _er or "SURVIVAL" in _er else
               "MANUAL"       if "MANUAL" in _er else "CLOSED")
        # Compute SL savings: how much better than full SL?
        _exit_p = float(str(alert.get("Exit Price", 0)).replace("₹","").replace(",","") or 0)
        _sl_p   = float(str(alert.get("Current Stop Loss",0)).replace("₹","").replace(",","") or 0)
        _entry  = float(str(alert.get("Entry", 0)).replace("₹","").replace(",","") or 0)
        _lots   = int(alert.get("_lots", 1))
        _lsz    = int(alert.get("_lot_size", NIFTY_LOT_SIZE))
        _qty    = _lots * _lsz
        _sl_saved_pct = 0.0
        _sl_saved_inr = 0.0
        if _sl_p > 0 and _exit_p > _sl_p and _entry > 0:
            # Guardian exited ABOVE the SL: _exit_p > _sl_p = good exit
            _sl_saved_pct = (_exit_p - _sl_p) / _entry * 100
            _sl_saved_inr = (_exit_p - _sl_p) * _qty
        conn.execute("""
            INSERT INTO trade_history
              (uuid, contract, strategy, signal, entry_price, exit_price,
               stop_loss, target, profit_pct, profit_inr, exit_reason,
               entry_time, exit_time, trade_date, bull_score, confidence, conf_tier,
               guardian_action, sl_hit_price, sl_saved_pct, sl_saved_inr,
               health_at_exit, survival_at_exit, lots, lot_size)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            alert.get("alert_uuid", ""),
            alert.get("Contract", ""),
            alert.get("Strategy", ""),
            alert.get("Signal", ""),
            _entry,
            _exit_p,
            _sl_p,
            float(str(alert.get("Current Target",0)).replace("₹","").replace(",","") or 0),
            round(pnl_pct, 2),
            round(pnl_inr, 2),
            exit_reason,
            alert.get("Arrival Time", ""),
            alert.get("Exit Time", datetime.now().strftime("%d-%b %H:%M")),
            datetime.now().strftime("%Y-%m-%d"),
            int(alert.get("Entry Bull Score", 0) or 0),
            int(alert.get("Entry Confidence", 0) or 0),
            alert.get("Entry Conf Tier", ""),
            _ga,
            _sl_p if "SL_HIT" in _ga else 0.0,
            round(_sl_saved_pct, 2),
            round(_sl_saved_inr, 2),
            int(alert.get("_health_at_exit", 0) or 0),
            int(alert.get("_survival_at_exit", 0) or 0),
            _lots, _lsz,
        ))
        conn.commit()
        conn.close()
    except Exception as _e:
        _log(f"[TradeHistory] save_closed_trade failed: {_e}")


def _trade_value_as_float(value, default: float | None = 0.0) -> float | None:
    try:
        if value in (None, "", "—", "â€”", "N/A"):
            return default
        if isinstance(value, str):
            value = value.replace("₹", "").replace("â‚¹", "").replace(",", "").replace("%", "").replace("+", "").strip()
        return float(value)
    except Exception:
        return default


def _trade_value_as_int(value, default: int | None = None) -> int | None:
    numeric = _trade_value_as_float(value, None)
    if numeric is None:
        return default
    try:
        return int(numeric)
    except Exception:
        return default


def calculate_trade_quantity(trade: dict) -> int | None:
    if not isinstance(trade, dict):
        return None
    for key in ("quantity", "Quantity", "qty", "Qty", "trade_quantity", "filled_quantity"):
        qty = _trade_value_as_int(trade.get(key), None)
        if qty is not None and qty > 0:
            return qty

    lot_count = _trade_value_as_int(trade.get("lot_count"), None)
    lot_count_size = _trade_value_as_int(trade.get("lot_size"), None)
    if lot_count is not None and lot_count > 0 and lot_count_size is not None and lot_count_size > 0:
        return lot_count * lot_count_size

    lots = None
    for key in ("lots", "Lots"):
        lots = _trade_value_as_int(trade.get(key), None)
        if lots is not None and lots > 0:
            break
    lot_size = None
    for key in ("lot_size", "Lot Size", "lotSize"):
        lot_size = _trade_value_as_int(trade.get(key), None)
        if lot_size is not None and lot_size > 0:
            break
    if lots is not None and lots > 0 and lot_size is not None and lot_size > 0:
        return lots * lot_size

    private_lots = _trade_value_as_int(trade.get("_lots"), None)
    private_lot_size = _trade_value_as_int(trade.get("_lot_size"), None)
    if private_lots is not None and private_lots > 0 and private_lot_size is not None and private_lot_size > 0:
        return private_lots * private_lot_size

    private_qty = _trade_value_as_int(trade.get("_qty"), None)
    if private_qty is not None and private_qty > 0:
        return private_qty
    return None


def calculate_invested_amount(trade: dict) -> float | None:
    if not isinstance(trade, dict):
        return None
    for key in ("invested_amount", "capital_required", "invested", "Invested Exact"):
        invested = _trade_value_as_float(trade.get(key), None)
        if invested is not None and invested > 0:
            return round(invested, 2)
    entry = None
    for key in ("entry_price", "Entry", "entry", "Entry Price"):
        entry = _trade_value_as_float(trade.get(key), None)
        if entry is not None and entry > 0:
            break
    quantity = calculate_trade_quantity(trade)
    if entry is None or entry <= 0 or quantity is None or quantity <= 0:
        return None
    return round(entry * quantity, 2)


def calculate_trade_roi_pct(trade: dict) -> float | None:
    if not isinstance(trade, dict):
        return None
    invested = calculate_invested_amount(trade)
    if invested is None or invested <= 0:
        return None
    pnl = None
    for key in ("profit_inr", "pnl_inr", "Profit (₹)", "Profit (â‚¹)", "pnl"):
        pnl = _trade_value_as_float(trade.get(key), None)
        if pnl is not None:
            break
    if pnl is None:
        return None
    return round((pnl / invested) * 100.0, 2)


def format_compact_inr(value, *, signed: bool = False) -> str:
    amount = _trade_value_as_float(value, None)
    if amount is None:
        return "N/A"
    sign = "+" if amount > 0 else "-" if amount < 0 else ""
    abs_amount = abs(amount)
    if abs_amount >= 100000:
        rendered = f"₹{abs_amount / 100000:.2f}L"
    elif abs_amount >= 1000:
        rendered = f"₹{abs_amount / 1000:.1f}K"
    elif abs_amount >= 100:
        rendered = f"₹{abs_amount:,.0f}"
    else:
        rendered = f"₹{abs_amount:,.2f}"
    if signed and sign:
        return f"{sign}{rendered}"
    if not signed and amount < 0:
        return f"-{rendered}"
    return rendered


def normalize_trade_metrics(trade: dict) -> dict:
    quantity = calculate_trade_quantity(trade)
    invested_amount = calculate_invested_amount(trade)
    roi_pct = calculate_trade_roi_pct(trade)
    premium_move_pct = None
    for key in ("profit_pct", "pnl_pct", "premium_move_pct", "Profit %"):
        premium_move_pct = _trade_value_as_float(trade.get(key), None)
        if premium_move_pct is not None:
            break
    return {
        "quantity": quantity,
        "invested_amount": invested_amount,
        "roi_pct": roi_pct,
        "premium_move_pct": premium_move_pct,
    }


def load_trade_history(days: int = 5) -> list:
    """Load closed trades from the last N days for the Alert Log."""
    try:
        _ensure_trade_history_table()
        cutoff = (datetime.now() - __import__("datetime").timedelta(days=days)).strftime("%Y-%m-%d")
        conn   = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
        rows   = conn.execute("""
            SELECT uuid, contract, strategy, signal, entry_price, exit_price,
                   stop_loss, target, profit_pct, profit_inr, exit_reason,
                   entry_time, exit_time, trade_date, bull_score, confidence, conf_tier,
                   lots, lot_size
            FROM trade_history
            WHERE trade_date >= ?
            ORDER BY id DESC
            LIMIT 200
        """, (cutoff,)).fetchall()
        conn.close()
        result = []
        for r in rows:
            metrics = normalize_trade_metrics({
                "entry_price": r[4],
                "exit_price": r[5],
                "profit_pct": r[8],
                "profit_inr": r[9],
                "lots": r[17],
                "lot_size": r[18],
            })
            invested_amount = metrics.get("invested_amount")
            roi_pct = metrics.get("roi_pct")
            quantity = metrics.get("quantity")
            result.append({
                "Time":        r[12] or "",  # exit_time
                "Contract":    r[1],
                "Entry_Time":  r[11] or "",
                "Exit_Time":   r[12] or "",
                "Strategy":    r[2],
                "Signal":      r[3],
                "Entry":       f"₹{r[4]:,.2f}" if r[4] else "—",
                "Stop Loss":   f"₹{r[6]:,.2f}" if r[6] else "—",
                "Target":      f"₹{r[7]:,.2f}" if r[7] else "—",
                "Exit":        f"₹{r[5]:,.2f}" if r[5] else "—",
                "Invested":    format_compact_inr(invested_amount) if invested_amount is not None else "—",
                "Invested Exact": invested_amount,
                "Profit (₹)":  f"₹{r[9]:+,.0f}" if r[9] is not None else "—",
                "Profit %":    f"{r[8]:+.2f}%" if r[8] is not None else "—",
                "ROI %":       f"{roi_pct:+.2f}%" if roi_pct is not None else "—",
                "ROI Exact":   roi_pct,
                "Quantity":    quantity if quantity is not None else "—",
                "Lots":        r[17] if r[17] is not None else "—",
                "Lot Size":    r[18] if r[18] is not None else "—",
                "Status":      "CLOSED",
                "Exit Reason": r[10] or "",
                "Bars":        "—",
                "raw_time":    datetime.now(),
            })
        return result
    except Exception as _e:
        _log(f"[TradeHistory] load failed: {_e}")
        return []


def _ensure_alert_lifecycle_table():
    """
    alert_lifecycle_log — traces each alert through 5 stages:
    SIGNAL_DETECTED → DB_SAVED → SESSION_UPDATED → GUARDIAN_STARTED → TELEGRAM_SENT
    Used by the Alert Audit dashboard to answer "where did alert X get lost?"
    """
    conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS alert_lifecycle_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            uuid        TEXT NOT NULL,
            contract    TEXT NOT NULL,
            stage       TEXT NOT NULL,
            status      TEXT NOT NULL DEFAULT 'OK',
            detail      TEXT,
            ts          TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now','localtime'))
        )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alc_uuid ON alert_lifecycle_log(uuid)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alc_ts   ON alert_lifecycle_log(ts)")
    conn.commit()
    conn.close()


def log_alert_stage(uuid: str, contract: str, stage: str,
                    status: str = "OK", detail: str = "") -> None:
    """
    Record one lifecycle stage for an alert UUID.
    Stages: SIGNAL_DETECTED, DB_SAVED, SESSION_UPDATED,
            GUARDIAN_STARTED, TELEGRAM_SENT, UI_VISIBLE
    """
    try:
        _ensure_alert_lifecycle_table()
        conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
        conn.execute(
            "INSERT INTO alert_lifecycle_log (uuid, contract, stage, status, detail) VALUES (?,?,?,?,?)",
            (uuid, contract, stage, status, str(detail)[:200])
        )
        conn.commit()
        conn.close()
    except Exception:
        pass   # lifecycle logging must never crash the registration path


def get_alert_lifecycle(date_str: str = None) -> list:
    """
    Return all lifecycle records for today (or given date YYYY-MM-DD).
    Returns list of dicts for display in the audit table.
    """
    try:
        _ensure_alert_lifecycle_table()
        _d = date_str or datetime.now().strftime("%Y-%m-%d")
        conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
        rows = conn.execute(
            "SELECT uuid, contract, stage, status, detail, ts FROM alert_lifecycle_log "
            "WHERE ts LIKE ? ORDER BY ts DESC LIMIT 200",
            (f"{_d}%",)
        ).fetchall()
        conn.close()
        return [{"UUID": r[0], "Contract": r[1], "Stage": r[2],
                 "Status": r[3], "Detail": r[4], "Time": r[5][-8:]} for r in rows]
    except Exception:
        return []


def _ensure_alert_candidate_audit_table():
    conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS alert_candidate_audit (
            candidate_id TEXT PRIMARY KEY,
            dedupe_key TEXT,
            timestamp TEXT,
            market_date TEXT,
            symbol TEXT,
            side TEXT,
            contract TEXT,
            profile TEXT,
            mode TEXT,
            current_decision TEXT,
            v2_decision TEXT,
            comparison TEXT,
            buy_count INTEGER,
            sell_count INTEGER,
            threshold_value INTEGER,
            user_threshold INTEGER,
            effective_threshold INTEGER,
            agreeing_strategies TEXT,
            opposing_strategies TEXT,
            agreeing_families TEXT,
            scores_json TEXT,
            sub_scores_json TEXT,
            bonuses_json TEXT,
            penalties_json TEXT,
            base_score REAL,
            final_score REAL,
            required_score REAL,
            weakest_component TEXT,
            failure_reasons TEXT,
            spot_price_at_candidate REAL,
            option_price_at_candidate REAL,
            current_reason TEXT,
            v2_reason TEXT,
            repeat_count INTEGER DEFAULT 1,
            first_seen TEXT,
            last_seen TEXT,
            registered_alert_id TEXT,
            final_trade_pnl REAL,
            guardian_exit_reason TEXT,
            option_price_after_1_candle REAL,
            option_price_after_2_candles REAL,
            option_price_after_3_candles REAL,
            return_after_5m REAL,
            return_after_10m REAL,
            return_after_15m REAL,
            return_after_30m REAL,
            max_favourable_excursion REAL,
            max_adverse_excursion REAL,
            time_to_mfe TEXT,
            time_to_mae TEXT,
            simulated_sl_hit INTEGER DEFAULT 0,
            simulated_target_hit INTEGER DEFAULT 0,
            outcome_ready_state TEXT DEFAULT 'PENDING_INPUTS',
            outcome_status TEXT DEFAULT 'PENDING',
            trade_link_status TEXT DEFAULT 'UNMATCHED',
            reconciliation_status TEXT DEFAULT 'PENDING',
            reconciliation_error TEXT,
            last_reconciled_ts TEXT,
            end_of_session_outcome TEXT,
            target_price REAL,
            stop_loss_price REAL,
            price_after_5m REAL,
            price_after_10m REAL,
            price_after_15m REAL,
            price_after_30m REAL,
            return_5m_pct REAL,
            return_10m_pct REAL,
            return_15m_pct REAL,
            return_30m_pct REAL,
            mfe_30m REAL,
            mae_30m REAL,
            mfe_30m_timestamp TEXT,
            mae_30m_timestamp TEXT,
            time_to_mfe_30m_minutes REAL,
            time_to_mae_30m_minutes REAL,
            mfe_session REAL,
            mae_session REAL,
            mfe_session_timestamp TEXT,
            mae_session_timestamp TEXT,
            time_to_mfe_session_minutes REAL,
            time_to_mae_session_minutes REAL,
            target_sl_sequence TEXT,
            target_sl_sequence_30m TEXT,
            target_sl_sequence_session TEXT,
            first_target_candle_index INTEGER,
            first_sl_candle_index INTEGER,
            first_target_timestamp TEXT,
            first_sl_timestamp TEXT,
            same_candle_ambiguous INTEGER DEFAULT 0,
            end_of_session_price REAL,
            end_of_session_return_pct REAL,
            outcome_calculation_version TEXT,
            outcome_last_updated TEXT
        )
    """)
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(alert_candidate_audit)")}
    for col, typ, default_sql in [
        ("user_threshold", "INTEGER", "0"),
        ("effective_threshold", "INTEGER", "0"),
        ("return_after_5m", "REAL", "NULL"),
        ("return_after_10m", "REAL", "NULL"),
        ("return_after_15m", "REAL", "NULL"),
        ("return_after_30m", "REAL", "NULL"),
        ("simulated_sl_hit", "INTEGER", "0"),
        ("simulated_target_hit", "INTEGER", "0"),
        ("outcome_ready_state", "TEXT", "'PENDING_INPUTS'"),
        ("outcome_status", "TEXT", "'PENDING'"),
        ("trade_link_status", "TEXT", "'UNMATCHED'"),
        ("reconciliation_status", "TEXT", "'PENDING'"),
        ("reconciliation_error", "TEXT", "NULL"),
        ("last_reconciled_ts", "TEXT", "NULL"),
        ("end_of_session_outcome", "TEXT", "NULL"),
        ("target_price", "REAL", "NULL"),
        ("stop_loss_price", "REAL", "NULL"),
        ("price_after_5m", "REAL", "NULL"),
        ("price_after_10m", "REAL", "NULL"),
        ("price_after_15m", "REAL", "NULL"),
        ("price_after_30m", "REAL", "NULL"),
        ("return_5m_pct", "REAL", "NULL"),
        ("return_10m_pct", "REAL", "NULL"),
        ("return_15m_pct", "REAL", "NULL"),
        ("return_30m_pct", "REAL", "NULL"),
        ("mfe_30m", "REAL", "NULL"),
        ("mae_30m", "REAL", "NULL"),
        ("mfe_30m_timestamp", "TEXT", "NULL"),
        ("mae_30m_timestamp", "TEXT", "NULL"),
        ("time_to_mfe_30m_minutes", "REAL", "NULL"),
        ("time_to_mae_30m_minutes", "REAL", "NULL"),
        ("mfe_session", "REAL", "NULL"),
        ("mae_session", "REAL", "NULL"),
        ("mfe_session_timestamp", "TEXT", "NULL"),
        ("mae_session_timestamp", "TEXT", "NULL"),
        ("time_to_mfe_session_minutes", "REAL", "NULL"),
        ("time_to_mae_session_minutes", "REAL", "NULL"),
        ("target_sl_sequence", "TEXT", "NULL"),
        ("target_sl_sequence_30m", "TEXT", "NULL"),
        ("target_sl_sequence_session", "TEXT", "NULL"),
        ("first_target_candle_index", "INTEGER", "NULL"),
        ("first_sl_candle_index", "INTEGER", "NULL"),
        ("first_target_timestamp", "TEXT", "NULL"),
        ("first_sl_timestamp", "TEXT", "NULL"),
        ("same_candle_ambiguous", "INTEGER", "0"),
        ("end_of_session_price", "REAL", "NULL"),
        ("end_of_session_return_pct", "REAL", "NULL"),
        ("outcome_calculation_version", "TEXT", "NULL"),
        ("outcome_last_updated", "TEXT", "NULL"),
    ]:
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE alert_candidate_audit ADD COLUMN {col} {typ} DEFAULT {default_sql}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alert_candidate_dedupe ON alert_candidate_audit(dedupe_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alert_candidate_ts ON alert_candidate_audit(timestamp)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alert_candidate_market_date ON alert_candidate_audit(market_date)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alert_candidate_outcome_status ON alert_candidate_audit(outcome_status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_alert_candidate_outcome_version ON alert_candidate_audit(outcome_calculation_version)")
    conn.commit()
    conn.close()


def _safe_db_timestamp(value):
    if value in (None, ""):
        return None
    try:
        return pd.Timestamp(value)
    except Exception:
        return None


def _audit_json_loads(value, default):
    try:
        if value in (None, ""):
            return default
        return json.loads(value)
    except Exception:
        return default


PREDICTIVE_OUTCOME_VERSION = "predictive_outcome_v2"
PREDICTIVE_AMBIGUITY_POLICY_EXCLUDE = "EXCLUDE"
PREDICTIVE_AMBIGUITY_POLICY_CONSERVATIVE = "CONSERVATIVE_SL_FIRST"
PREDICTIVE_AMBIGUITY_POLICY_OPTIMISTIC = "OPTIMISTIC_TARGET_FIRST"
PREDICTIVE_DEFAULT_AMBIGUITY_POLICY = PREDICTIVE_AMBIGUITY_POLICY_EXCLUDE
PREDICTIVE_PARTIAL_STATES = (
    "PENDING",
    "PARTIAL_5M",
    "PARTIAL_10M",
    "PARTIAL_15M",
    "PARTIAL_30M",
    "AWAITING_SESSION_CLOSE",
)


def _candidate_session_close_ts(candidate_ts) -> pd.Timestamp | None:
    ts = _normalize_market_timestamp(candidate_ts)
    if ts is None:
        return None
    return ts.normalize() + pd.Timedelta(hours=15, minutes=30)


def _is_session_closed(candidate_ts, *, now_ts=None) -> bool:
    session_close = _candidate_session_close_ts(candidate_ts)
    now = _normalize_market_timestamp(now_ts or datetime.now())
    if session_close is None or now is None:
        return False
    return now >= session_close


def _prepare_candidate_history_frame(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    if not isinstance(out.index, pd.DatetimeIndex):
        if "timestamp" in out.columns:
            out.index = pd.to_datetime(out["timestamp"], errors="coerce")
        else:
            out.index = pd.to_datetime(out.index, errors="coerce")
    out = out[~pd.isna(out.index)]
    if out.index.tz is None:
        out.index = out.index.tz_localize("Asia/Kolkata")
    else:
        out.index = out.index.tz_convert("Asia/Kolkata")
    out = out.sort_index(kind="stable")
    out = out[~out.index.duplicated(keep="last")]
    for column in ("open", "high", "low", "close"):
        if column in out.columns:
            out[column] = pd.to_numeric(out[column], errors="coerce").astype(float)
    return out


def _window_close_price(frame: pd.DataFrame, candle_index: int) -> float | None:
    if candle_index < 0 or len(frame) <= candle_index:
        return None
    value = frame["close"].iloc[candle_index]
    return None if pd.isna(value) else float(value)


def _window_return_pct(entry: float, price: float | None) -> float | None:
    if price is None or entry <= 0:
        return None
    return round(((float(price) / float(entry)) - 1.0) * 100.0, 2)


def _minutes_from_candidate(candidate_ts: pd.Timestamp, event_ts: pd.Timestamp | None) -> float | None:
    if candidate_ts is None or event_ts is None:
        return None
    return round(float((event_ts - candidate_ts).total_seconds()) / 60.0, 2)


def _sequence_outcome_from_positions(first_target_pos: int | None, first_stop_pos: int | None) -> tuple[str, int]:
    if first_target_pos is None and first_stop_pos is None:
        return "NO_EXIT_TRIGGER", 0
    if first_target_pos is not None and first_stop_pos is None:
        return "TARGET_BEFORE_SL", 0
    if first_stop_pos is not None and first_target_pos is None:
        return "SL_BEFORE_TARGET", 0
    if first_target_pos == first_stop_pos:
        return "AMBIGUOUS_SAME_CANDLE", 1
    return ("TARGET_BEFORE_SL", 0) if first_target_pos < first_stop_pos else ("SL_BEFORE_TARGET", 0)


def resolve_ambiguous_sequence_outcome(sequence: str | None, policy: str = PREDICTIVE_DEFAULT_AMBIGUITY_POLICY) -> str | None:
    seq = str(sequence or "").upper()
    if seq != "AMBIGUOUS_SAME_CANDLE":
        return sequence
    normalized_policy = str(policy or PREDICTIVE_DEFAULT_AMBIGUITY_POLICY).upper()
    if normalized_policy == PREDICTIVE_AMBIGUITY_POLICY_CONSERVATIVE:
        return "SL_BEFORE_TARGET"
    if normalized_policy == PREDICTIVE_AMBIGUITY_POLICY_OPTIMISTIC:
        return "TARGET_BEFORE_SL"
    return None


def _evaluate_target_sl_sequence(frame: pd.DataFrame, target_price: float | None, stop_loss_price: float | None) -> dict:
    base = {
        "sequence": "OUTCOME_INVALID",
        "same_candle_ambiguous": 0,
        "first_target_candle_index": None,
        "first_sl_candle_index": None,
        "first_target_timestamp": None,
        "first_sl_timestamp": None,
        "simulated_target_hit": 0,
        "simulated_sl_hit": 0,
        "error": None,
    }
    if frame.empty:
        base["error"] = "insufficient_future_candles"
        return base
    if target_price in (None, "") or stop_loss_price in (None, ""):
        base["error"] = "target_or_stop_missing"
        return base
    try:
        target_value = float(target_price)
        stop_value = float(stop_loss_price)
    except Exception:
        base["error"] = "target_or_stop_invalid"
        return base
    if not math.isfinite(target_value) or not math.isfinite(stop_value) or target_value <= 0 or stop_value <= 0 or target_value <= stop_value:
        base["error"] = "target_or_stop_invalid"
        return base

    high_values = pd.to_numeric(frame["high"], errors="coerce")
    low_values = pd.to_numeric(frame["low"], errors="coerce")
    if high_values.isna().any() or low_values.isna().any():
        base["error"] = "ohlc_nan_values"
        return base

    target_positions = np.flatnonzero(high_values.to_numpy(dtype=float) >= target_value)
    stop_positions = np.flatnonzero(low_values.to_numpy(dtype=float) <= stop_value)
    first_target_pos = int(target_positions[0]) if len(target_positions) else None
    first_stop_pos = int(stop_positions[0]) if len(stop_positions) else None
    sequence, ambiguous = _sequence_outcome_from_positions(first_target_pos, first_stop_pos)
    return {
        "sequence": sequence,
        "same_candle_ambiguous": ambiguous,
        "first_target_candle_index": first_target_pos,
        "first_sl_candle_index": first_stop_pos,
        "first_target_timestamp": str(frame.index[first_target_pos]) if first_target_pos is not None else None,
        "first_sl_timestamp": str(frame.index[first_stop_pos]) if first_stop_pos is not None else None,
        "simulated_target_hit": int(first_target_pos is not None),
        "simulated_sl_hit": int(first_stop_pos is not None),
        "error": None,
    }


def _window_excursions(frame: pd.DataFrame, entry_price: float, candidate_ts: pd.Timestamp, *, prefix: str) -> dict:
    blank = {
        f"mfe_{prefix}": None,
        f"mae_{prefix}": None,
        f"mfe_{prefix}_timestamp": None,
        f"mae_{prefix}_timestamp": None,
        f"time_to_mfe_{prefix}_minutes": None,
        f"time_to_mae_{prefix}_minutes": None,
    }
    if frame.empty or entry_price <= 0:
        return blank
    high_series = ((pd.to_numeric(frame["high"], errors="coerce") / max(entry_price, 1e-6)) - 1.0) * 100.0
    low_series = ((pd.to_numeric(frame["low"], errors="coerce") / max(entry_price, 1e-6)) - 1.0) * 100.0
    if high_series.isna().any() or low_series.isna().any():
        return blank
    mfe_idx = int(high_series.to_numpy().argmax()) if len(high_series) else 0
    mae_idx = int(low_series.to_numpy().argmin()) if len(low_series) else 0
    mfe_ts = frame.index[mfe_idx] if len(frame.index) > mfe_idx else None
    mae_ts = frame.index[mae_idx] if len(frame.index) > mae_idx else None
    return {
        f"mfe_{prefix}": round(float(high_series.iloc[mfe_idx]), 2) if len(high_series) else None,
        f"mae_{prefix}": round(float(low_series.iloc[mae_idx]), 2) if len(low_series) else None,
        f"mfe_{prefix}_timestamp": str(mfe_ts) if mfe_ts is not None else None,
        f"mae_{prefix}_timestamp": str(mae_ts) if mae_ts is not None else None,
        f"time_to_mfe_{prefix}_minutes": _minutes_from_candidate(candidate_ts, mfe_ts),
        f"time_to_mae_{prefix}_minutes": _minutes_from_candidate(candidate_ts, mae_ts),
    }


def save_alert_candidate_audit(record: dict) -> None:
    try:
        import json as _json
        _ensure_alert_candidate_audit_table()
        conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
        dedupe_key = str(record.get("dedupe_key") or record.get("candidate_id") or "")
        existing = conn.execute(
            "SELECT candidate_id, repeat_count, first_seen FROM alert_candidate_audit WHERE dedupe_key = ? ORDER BY last_seen DESC LIMIT 1",
            (dedupe_key,),
        ).fetchone()
        candidate_id = str(record.get("candidate_id") or "")
        now_ts = str(record.get("timestamp") or datetime.now().isoformat(timespec="seconds"))
        if existing:
            conn.execute(
                """
                UPDATE alert_candidate_audit
                   SET last_seen = ?, repeat_count = ?, current_decision = ?, v2_decision = ?,
                       comparison = ?, scores_json = ?, sub_scores_json = ?, bonuses_json = ?,
                       penalties_json = ?, base_score = ?, final_score = ?, required_score = ?,
                       weakest_component = ?, failure_reasons = ?, current_reason = ?, v2_reason = ?,
                       user_threshold = ?, effective_threshold = ?, target_price = ?, stop_loss_price = ?
                 WHERE candidate_id = ?
                """,
                (
                    now_ts,
                    int(existing[1] or 1) + 1,
                    record.get("current_decision"),
                    record.get("v2_decision"),
                    record.get("comparison"),
                    _json.dumps(record.get("scores") or {}, default=str, sort_keys=True),
                    _json.dumps(record.get("sub_scores") or {}, default=str, sort_keys=True),
                    _json.dumps(record.get("bonuses") or {}, default=str, sort_keys=True),
                    _json.dumps(record.get("penalties") or {}, default=str, sort_keys=True),
                    record.get("base_score"),
                    record.get("final_score"),
                    record.get("required_score"),
                    record.get("weakest_component"),
                    _json.dumps(record.get("failure_reasons") or [], default=str, sort_keys=True),
                    record.get("current_reason"),
                    record.get("v2_reason"),
                    record.get("user_threshold"),
                    record.get("effective_threshold"),
                    record.get("target_price"),
                    record.get("stop_loss_price"),
                    existing[0],
                ),
            )
        else:
            conn.execute(
                """
                INSERT OR REPLACE INTO alert_candidate_audit (
                    candidate_id, dedupe_key, timestamp, market_date, symbol, side, contract,
                    profile, mode, current_decision, v2_decision, comparison, buy_count, sell_count,
                    threshold_value, user_threshold, effective_threshold, agreeing_strategies, opposing_strategies, agreeing_families,
                    scores_json, sub_scores_json, bonuses_json, penalties_json, base_score, final_score,
                    required_score, weakest_component, failure_reasons, spot_price_at_candidate,
                    option_price_at_candidate, current_reason, v2_reason, repeat_count, first_seen,
                    last_seen, registered_alert_id, final_trade_pnl, guardian_exit_reason, target_price, stop_loss_price
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    candidate_id,
                    dedupe_key,
                    now_ts,
                    record.get("market_date"),
                    record.get("symbol"),
                    record.get("side"),
                    record.get("contract"),
                    record.get("profile"),
                    record.get("mode"),
                    record.get("current_decision"),
                    record.get("v2_decision"),
                    record.get("comparison"),
                    record.get("buy_count"),
                    record.get("sell_count"),
                    record.get("threshold_value"),
                    record.get("user_threshold"),
                    record.get("effective_threshold"),
                    _json.dumps(record.get("agreeing_strategies") or [], default=str, sort_keys=True),
                    _json.dumps(record.get("opposing_strategies") or [], default=str, sort_keys=True),
                    _json.dumps(record.get("agreeing_families") or [], default=str, sort_keys=True),
                    _json.dumps(record.get("scores") or {}, default=str, sort_keys=True),
                    _json.dumps(record.get("sub_scores") or {}, default=str, sort_keys=True),
                    _json.dumps(record.get("bonuses") or {}, default=str, sort_keys=True),
                    _json.dumps(record.get("penalties") or {}, default=str, sort_keys=True),
                    record.get("base_score"),
                    record.get("final_score"),
                    record.get("required_score"),
                    record.get("weakest_component"),
                    _json.dumps(record.get("failure_reasons") or [], default=str, sort_keys=True),
                    record.get("spot_price_at_candidate"),
                    record.get("option_price_at_candidate"),
                    record.get("current_reason"),
                    record.get("v2_reason"),
                    1,
                    now_ts,
                    now_ts,
                    record.get("registered_alert_id"),
                    record.get("final_trade_pnl"),
                    record.get("guardian_exit_reason"),
                    record.get("target_price"),
                    record.get("stop_loss_price"),
                ),
            )
        conn.commit()
        conn.close()
    except Exception as exc:
        _log(f"[CandidateAudit] save failed: {exc}")


def _link_trade_for_candidate(candidate: dict, trades: list[dict], *, max_window_minutes: int) -> tuple[dict | None, str]:
    candidate_ts = _safe_db_timestamp(candidate.get("timestamp"))
    if candidate_ts is None:
        return None, "UNMATCHED"
    registered_alert_id = str(candidate.get("registered_alert_id") or "")
    side = str(candidate.get("side") or "")
    contract = str(candidate.get("contract") or "")
    max_delta = pd.Timedelta(minutes=int(max_window_minutes or 30))

    if registered_alert_id:
        for trade in trades:
            if str(trade.get("uuid") or "") == registered_alert_id:
                entry_ts = _safe_db_timestamp(trade.get("entry_time"))
                if entry_ts is not None and entry_ts >= candidate_ts:
                    return trade, "REGISTERED_ALERT_ID"

    exact_uuid = str(candidate.get("candidate_id") or "")
    for trade in trades:
        if exact_uuid and str(trade.get("uuid") or "") == exact_uuid:
            entry_ts = _safe_db_timestamp(trade.get("entry_time"))
            if entry_ts is not None and entry_ts >= candidate_ts:
                return trade, "EXACT_UUID"

    candidates = []
    for trade in trades:
        if str(trade.get("contract") or "") != contract:
            continue
        if side and str(trade.get("side") or "") not in ("", side):
            continue
        entry_ts = _safe_db_timestamp(trade.get("entry_time"))
        if entry_ts is None or entry_ts < candidate_ts:
            continue
        delta = entry_ts - candidate_ts
        if delta > max_delta:
            continue
        candidates.append((delta, trade))
    if len(candidates) == 1:
        return candidates[0][1], "BOUNDED_WINDOW"
    if len(candidates) > 1:
        return None, "UNMATCHED"
    return None, "UNMATCHED"


def _compute_candidate_outcomes(contract: str, candidate_ts, entry_price: float | None, target_price: float | None, stop_loss_price: float | None, *, now_ts=None) -> dict:
    df = get_data_from_db(contract, timeframe_key="5m")
    if df is None or df.empty:
        return {"reconciliation_status": "FAILED", "reconciliation_error": "option_history_unavailable", "outcome_ready_state": "PENDING", "outcome_status": "FAILED"}
    if "open" not in df.columns or "high" not in df.columns or "low" not in df.columns or "close" not in df.columns:
        return {"reconciliation_status": "FAILED", "reconciliation_error": "option_history_missing_ohlc", "outcome_ready_state": "FAILED", "outcome_status": "FAILED"}
    ts = _normalize_market_timestamp(candidate_ts)
    if ts is None:
        return {"reconciliation_status": "FAILED", "reconciliation_error": "candidate_timestamp_invalid", "outcome_ready_state": "FAILED", "outcome_status": "FAILED"}
    prepared = _prepare_candidate_history_frame(df)
    future_df = prepared[prepared.index >= ts]
    if future_df.empty:
        return {"reconciliation_status": "PENDING", "reconciliation_error": None, "outcome_ready_state": "PENDING", "outcome_status": "PENDING"}
    entry = float(entry_price) if entry_price not in (None, "") else float(pd.to_numeric(future_df["close"], errors="coerce").iloc[0])
    if not math.isfinite(entry) or entry <= 0:
        return {"reconciliation_status": "FAILED", "reconciliation_error": "entry_price_invalid", "outcome_ready_state": "FAILED", "outcome_status": "FAILED"}
    if future_df[["high", "low", "close"]].isna().any().any():
        return {"reconciliation_status": "FAILED", "reconciliation_error": "option_history_nan_ohlc", "outcome_ready_state": "FAILED", "outcome_status": "FAILED"}

    session_close = _candidate_session_close_ts(ts)
    if session_close is None:
        return {"reconciliation_status": "FAILED", "reconciliation_error": "candidate_session_invalid", "outcome_ready_state": "FAILED", "outcome_status": "FAILED"}
    now_marker = _normalize_market_timestamp(now_ts or datetime.now())
    availability_end = session_close if now_marker is None else min(session_close, now_marker)
    session_df = future_df[future_df.index <= availability_end]
    if session_df.empty:
        return {"reconciliation_status": "PENDING", "reconciliation_error": None, "outcome_ready_state": "PENDING", "outcome_status": "PENDING"}

    sampled_30m = session_df.iloc[: min(len(session_df), 7)]
    price_after_5m = _window_close_price(session_df, 1)
    price_after_10m = _window_close_price(session_df, 2)
    price_after_15m = _window_close_price(session_df, 3)
    price_after_30m = _window_close_price(session_df, 6)
    if len(session_df) >= 7:
        partial_state = "AWAITING_SESSION_CLOSE"
    elif len(session_df) >= 4:
        partial_state = "PARTIAL_15M"
    elif len(session_df) >= 3:
        partial_state = "PARTIAL_10M"
    elif len(session_df) >= 2:
        partial_state = "PARTIAL_5M"
    else:
        partial_state = "PENDING"

    seq_30m = _evaluate_target_sl_sequence(sampled_30m, target_price, stop_loss_price)
    seq_session = _evaluate_target_sl_sequence(session_df, target_price, stop_loss_price)
    if seq_30m.get("error"):
        return {
            "reconciliation_status": "FAILED",
            "reconciliation_error": seq_30m.get("error"),
            "outcome_ready_state": "FAILED",
            "outcome_status": "FAILED",
        }

    session_closed = _is_session_closed(ts, now_ts=now_ts)
    outcome_status = "FINAL" if session_closed else partial_state
    end_price = _window_close_price(session_df, len(session_df) - 1)
    outcome = {
        "option_price_after_1_candle": price_after_5m,
        "option_price_after_2_candles": price_after_10m,
        "option_price_after_3_candles": price_after_15m,
        "price_after_5m": price_after_5m,
        "price_after_10m": price_after_10m,
        "price_after_15m": price_after_15m,
        "price_after_30m": price_after_30m,
        "return_after_5m": _window_return_pct(entry, price_after_5m),
        "return_after_10m": _window_return_pct(entry, price_after_10m),
        "return_after_15m": _window_return_pct(entry, price_after_15m),
        "return_after_30m": _window_return_pct(entry, price_after_30m),
        "return_5m_pct": _window_return_pct(entry, price_after_5m),
        "return_10m_pct": _window_return_pct(entry, price_after_10m),
        "return_15m_pct": _window_return_pct(entry, price_after_15m),
        "return_30m_pct": _window_return_pct(entry, price_after_30m),
        "simulated_target_hit": seq_30m["simulated_target_hit"],
        "simulated_sl_hit": seq_30m["simulated_sl_hit"],
        "target_sl_sequence": seq_session["sequence"],
        "target_sl_sequence_30m": seq_30m["sequence"],
        "target_sl_sequence_session": seq_session["sequence"],
        "first_target_candle_index": seq_session["first_target_candle_index"],
        "first_sl_candle_index": seq_session["first_sl_candle_index"],
        "first_target_timestamp": seq_session["first_target_timestamp"],
        "first_sl_timestamp": seq_session["first_sl_timestamp"],
        "same_candle_ambiguous": seq_session["same_candle_ambiguous"],
        "end_of_session_outcome": seq_session["sequence"] if session_closed else None,
        "end_of_session_price": end_price,
        "end_of_session_return_pct": _window_return_pct(entry, end_price),
        "outcome_ready_state": outcome_status,
        "outcome_status": outcome_status,
        "reconciliation_status": outcome_status,
        "reconciliation_error": None,
        "outcome_calculation_version": PREDICTIVE_OUTCOME_VERSION,
        "outcome_last_updated": datetime.now().isoformat(timespec="seconds"),
    }
    outcome.update(_window_excursions(sampled_30m, entry, ts, prefix="30m"))
    outcome.update(_window_excursions(session_df, entry, ts, prefix="session"))
    outcome["max_favourable_excursion"] = outcome.get("mfe_30m")
    outcome["max_adverse_excursion"] = outcome.get("mae_30m")
    outcome["time_to_mfe"] = outcome.get("mfe_30m_timestamp")
    outcome["time_to_mae"] = outcome.get("mae_30m_timestamp")
    return outcome


def reconcile_alert_candidate_outcomes(limit: int = 200, *, force_reconcile: bool = False, recompute_version: str | None = None, now_ts=None, dry_run: bool = False) -> dict:
    try:
        _ensure_alert_candidate_audit_table()
        _ensure_trade_history_table()
        conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        trade_cols = {row[1] for row in conn.execute("PRAGMA table_info(trade_history)")}
        trade_order_col = "id" if "id" in trade_cols else "rowid"
        conditions = []
        params: list[object] = []
        if recompute_version:
            conditions.append("(outcome_calculation_version IS NULL OR outcome_calculation_version != ?)")
            params.append(str(recompute_version))
        elif not force_reconcile:
            conditions.append("(outcome_status IS NULL OR outcome_status IN ('PENDING', 'PARTIAL_5M', 'PARTIAL_10M', 'PARTIAL_15M', 'PARTIAL_30M', 'AWAITING_SESSION_CLOSE', 'FAILED'))")
        where_sql = " OR ".join(conditions) if conditions else "1=1"
        params.append(int(limit or 200))
        rows = conn.execute(
            f"""
            SELECT *
            FROM alert_candidate_audit
            WHERE {where_sql}
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            tuple(params),
        ).fetchall()
        trade_rows = conn.execute(
            f"""
            SELECT uuid, contract, side, entry_time, exit_time, exit_reason, profit_inr
            FROM trade_history
            ORDER BY {trade_order_col} DESC
            LIMIT 1000
            """
        ).fetchall()
        trades = [dict(row) for row in trade_rows]
        counts = {
            "examined": 0,
            "recomputed": 0,
            "finalized": 0,
            "partial": 0,
            "ambiguous_same_candle": 0,
            "failed": 0,
        }
        for row in rows:
            candidate = dict(row)
            counts["examined"] += 1
            match, link_status = _link_trade_for_candidate(
                candidate,
                trades,
                max_window_minutes=30,
            )
            outcome = _compute_candidate_outcomes(
                str(candidate.get("contract") or ""),
                candidate.get("timestamp"),
                candidate.get("option_price_at_candidate"),
                candidate.get("target_price"),
                candidate.get("stop_loss_price"),
                now_ts=now_ts,
            )
            if match:
                candidate["registered_alert_id"] = candidate.get("registered_alert_id") or match.get("uuid")
                outcome["final_trade_pnl"] = match.get("profit_inr")
                outcome["guardian_exit_reason"] = match.get("exit_reason")
            counts["recomputed"] += 1
            if outcome.get("outcome_status") == "FINAL":
                counts["finalized"] += 1
            elif outcome.get("outcome_status") in PREDICTIVE_PARTIAL_STATES:
                counts["partial"] += 1
            if outcome.get("target_sl_sequence_session") == "AMBIGUOUS_SAME_CANDLE":
                counts["ambiguous_same_candle"] += 1
            if outcome.get("reconciliation_status") == "FAILED":
                counts["failed"] += 1
            if dry_run:
                continue
            conn.execute(
                """
                UPDATE alert_candidate_audit
                   SET registered_alert_id = COALESCE(registered_alert_id, ?),
                       final_trade_pnl = COALESCE(final_trade_pnl, ?),
                       guardian_exit_reason = COALESCE(guardian_exit_reason, ?),
                       option_price_after_1_candle = ?,
                       option_price_after_2_candles = ?,
                       option_price_after_3_candles = ?,
                       return_after_5m = ?,
                       return_after_10m = ?,
                       return_after_15m = ?,
                       return_after_30m = ?,
                       price_after_5m = ?,
                       price_after_10m = ?,
                       price_after_15m = ?,
                       price_after_30m = ?,
                       return_5m_pct = ?,
                       return_10m_pct = ?,
                       return_15m_pct = ?,
                       return_30m_pct = ?,
                       max_favourable_excursion = ?,
                       max_adverse_excursion = ?,
                       time_to_mfe = ?,
                       time_to_mae = ?,
                       mfe_30m = ?,
                       mae_30m = ?,
                       mfe_30m_timestamp = ?,
                       mae_30m_timestamp = ?,
                       time_to_mfe_30m_minutes = ?,
                       time_to_mae_30m_minutes = ?,
                       mfe_session = ?,
                       mae_session = ?,
                       mfe_session_timestamp = ?,
                       mae_session_timestamp = ?,
                       time_to_mfe_session_minutes = ?,
                       time_to_mae_session_minutes = ?,
                       simulated_sl_hit = ?,
                       simulated_target_hit = ?,
                       outcome_ready_state = ?,
                       outcome_status = ?,
                       trade_link_status = ?,
                       reconciliation_status = ?,
                       reconciliation_error = ?,
                       last_reconciled_ts = ?,
                       end_of_session_outcome = ?,
                       target_sl_sequence = ?,
                       target_sl_sequence_30m = ?,
                       target_sl_sequence_session = ?,
                       first_target_candle_index = ?,
                       first_sl_candle_index = ?,
                       first_target_timestamp = ?,
                       first_sl_timestamp = ?,
                       same_candle_ambiguous = ?,
                       end_of_session_price = ?,
                       end_of_session_return_pct = ?,
                       outcome_calculation_version = ?,
                       outcome_last_updated = ?
                 WHERE candidate_id = ?
                """,
                (
                    candidate.get("registered_alert_id"),
                    outcome.get("final_trade_pnl"),
                    outcome.get("guardian_exit_reason"),
                    outcome.get("option_price_after_1_candle"),
                    outcome.get("option_price_after_2_candles"),
                    outcome.get("option_price_after_3_candles"),
                    outcome.get("return_after_5m"),
                    outcome.get("return_after_10m"),
                    outcome.get("return_after_15m"),
                    outcome.get("return_after_30m"),
                    outcome.get("price_after_5m"),
                    outcome.get("price_after_10m"),
                    outcome.get("price_after_15m"),
                    outcome.get("price_after_30m"),
                    outcome.get("return_5m_pct"),
                    outcome.get("return_10m_pct"),
                    outcome.get("return_15m_pct"),
                    outcome.get("return_30m_pct"),
                    outcome.get("max_favourable_excursion"),
                    outcome.get("max_adverse_excursion"),
                    outcome.get("time_to_mfe"),
                    outcome.get("time_to_mae"),
                    outcome.get("mfe_30m"),
                    outcome.get("mae_30m"),
                    outcome.get("mfe_30m_timestamp"),
                    outcome.get("mae_30m_timestamp"),
                    outcome.get("time_to_mfe_30m_minutes"),
                    outcome.get("time_to_mae_30m_minutes"),
                    outcome.get("mfe_session"),
                    outcome.get("mae_session"),
                    outcome.get("mfe_session_timestamp"),
                    outcome.get("mae_session_timestamp"),
                    outcome.get("time_to_mfe_session_minutes"),
                    outcome.get("time_to_mae_session_minutes"),
                    outcome.get("simulated_sl_hit"),
                    outcome.get("simulated_target_hit"),
                    outcome.get("outcome_ready_state", "PENDING"),
                    outcome.get("outcome_status", "PENDING"),
                    link_status,
                    outcome.get("reconciliation_status", "PENDING"),
                    outcome.get("reconciliation_error"),
                    datetime.now().isoformat(timespec="seconds"),
                    outcome.get("end_of_session_outcome"),
                    outcome.get("target_sl_sequence"),
                    outcome.get("target_sl_sequence_30m"),
                    outcome.get("target_sl_sequence_session"),
                    outcome.get("first_target_candle_index"),
                    outcome.get("first_sl_candle_index"),
                    outcome.get("first_target_timestamp"),
                    outcome.get("first_sl_timestamp"),
                    outcome.get("same_candle_ambiguous"),
                    outcome.get("end_of_session_price"),
                    outcome.get("end_of_session_return_pct"),
                    outcome.get("outcome_calculation_version"),
                    outcome.get("outcome_last_updated"),
                    candidate.get("candidate_id"),
                ),
            )
        if not dry_run:
            conn.commit()
        conn.close()
        return counts
    except Exception as exc:
        _log(f"[CandidateAudit] reconcile failed: {exc}")
        return {"examined": 0, "recomputed": 0, "finalized": 0, "partial": 0, "ambiguous_same_candle": 0, "failed": 1}


def _ensure_live_alerts_table():
    """Create the open_live_alerts table and run any pending column migrations."""
    conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS open_live_alerts (
            contract TEXT PRIMARY KEY, strategy TEXT, signal TEXT,
            entry REAL, stop_loss REAL, target REAL,
            current_stop_loss REAL, current_target REAL, current_price REAL,
            status TEXT, action TEXT, last_update TEXT, summary TEXT,
            momentum TEXT, volume TEXT, trend TEXT, bias TEXT,
            action_notes TEXT, arrival_time TEXT, tsl_trigger REAL, tsl_trail REAL,
            historical_edge TEXT, exit_reason TEXT, exit_price REAL,
            exit_time TEXT, raw_time TEXT, full_state_json TEXT
        )
    """)
    # ── Schema migrations for databases created before full_state_json existed ─
    # ALTER TABLE is a no-op if the column already exists — safe to run every time.
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(open_live_alerts)")}
    if "full_state_json" not in existing_cols:
        conn.execute("ALTER TABLE open_live_alerts ADD COLUMN full_state_json TEXT")
        _log("[DB] Migrated open_live_alerts: added full_state_json column")
    conn.commit()
    conn.close()

def save_open_live_alert_state(alert: dict):
    _ensure_live_alerts_table()
    conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
    conn.execute("""
        INSERT OR REPLACE INTO open_live_alerts (
            contract, strategy, signal, entry, stop_loss, target,
            current_stop_loss, current_target, current_price, status,
            action, last_update, summary, momentum, volume, trend,
            bias, action_notes, arrival_time, tsl_trigger, tsl_trail,
            historical_edge, exit_reason, exit_price, exit_time, raw_time
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        alert.get("Contract"), alert.get("Strategy"), alert.get("Signal"),
        alert.get("Entry"), alert.get("Stop Loss"), alert.get("Target"),
        alert.get("Current Stop Loss"), alert.get("Current Target"), alert.get("Current Price"),
        alert.get("Status"), alert.get("Action"), alert.get("Last Update"),
        alert.get("Summary"), alert.get("Momentum"), alert.get("Volume"),
        alert.get("Trend"), alert.get("Bias"), alert.get("Action Notes"),
        alert.get("Arrival Time"), alert.get("tsl_trigger"), alert.get("tsl_trail"),
        alert.get("Historical Edge"), alert.get("Exit Reason"), alert.get("Exit Price"),
        alert.get("Exit Time"),
        str(alert.get("raw_time")) if alert.get("raw_time") is not None else None,
    ))
    conn.commit()
    conn.close()



def save_alert_full_state(alert: dict):
    """
    Save the COMPLETE alert dict as JSON (including Entry Snapshot, Guardian config).
    This enables full State Recovery after restarts.
    The existing save_open_live_alert_state only saves individual columns.
    """
    import json as _json
    try:
        _ensure_live_alerts_table()
        conn    = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
        contract = alert.get("Contract", "")
        if not contract:
            conn.close()
            return

        # Ensure full_state_json column exists (migration-safe)
        try:
            conn.execute("ALTER TABLE open_live_alerts ADD COLUMN full_state_json TEXT")
            conn.commit()
        except Exception:
            pass   # column already exists

        state_json = _json.dumps(alert, default=str)
        conn.execute(
            "UPDATE open_live_alerts SET full_state_json = ? WHERE contract = ?",
            (state_json, contract)
        )
        if conn.execute("SELECT changes()").fetchone()[0] == 0:
            # Row doesn't exist yet — insert it via the normal save path first
            conn.close()
            save_open_live_alert_state(alert)
            conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
            try:
                conn.execute("ALTER TABLE open_live_alerts ADD COLUMN full_state_json TEXT")
                conn.commit()
            except Exception:
                pass
            conn.execute(
                "UPDATE open_live_alerts SET full_state_json = ? WHERE contract = ?",
                (state_json, contract)
            )
        conn.commit()
        conn.close()
    except Exception:
        pass   # never fail on persistence


def is_contract_open_today(contract: str) -> bool:
    """
    Fast O(1) DB check: is there any record for this contract in open_live_alerts?
    Records are DELETED when the trade closes, so existence = OPEN.
    Called by _register_live_alert as a bulletproof duplicate guard.
    """
    try:
        _ensure_live_alerts_table()
        conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
        row = conn.execute(
            "SELECT 1 FROM open_live_alerts WHERE contract=? LIMIT 1",
            (contract,)
        ).fetchone()
        conn.close()
        return row is not None
    except Exception:
        return False   # On DB error, allow registration (fail-open is safer)


def delete_open_live_alert_state(contract: str):
    _ensure_live_alerts_table()
    conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
    conn.execute("DELETE FROM open_live_alerts WHERE contract = ?", (contract,))
    conn.commit()
    conn.close()

def clear_stale_alerts():
    """Delete previous-day alerts while preserving today's ISO, legacy, and time-only rows."""
    _ensure_live_alerts_table()
    today_iso = date.today().isoformat()
    today_dmy = date.today().strftime("%d-%b")
    conn  = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
    rows = conn.execute(
        "SELECT contract, arrival_time, last_update FROM open_live_alerts"
    ).fetchall()

    to_delete = []
    for contract, arrival_time, last_update in rows:
        at = str(arrival_time or "")
        lu = str(last_update or "")
        is_today = (
            at.startswith(today_iso) or
            at.startswith(today_dmy) or
            lu.startswith(today_iso) or
            lu.startswith(today_dmy) or
            (len(lu) <= 8 and ":" in lu)
        )
        if not is_today:
            to_delete.append((contract,))

    if to_delete:
        conn.executemany("DELETE FROM open_live_alerts WHERE contract = ?", to_delete)
    conn.commit()
    conn.close()
    _log(f"[Alerts] Cleared stale alerts (keeping today: {today_iso})")

def load_open_live_alerts(today_only: bool = True) -> dict:
    """Load alerts from DB. With today_only=True (default), skip previous-day alerts."""
    _ensure_live_alerts_table()
    conn   = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
    cursor = conn.execute("SELECT * FROM open_live_alerts")
    rows   = cursor.fetchall()
    cols   = [d[0] for d in cursor.description]
    conn.close()

    today  = date.today().isoformat()
    alerts = {}
    for row in rows:
        rd       = dict(zip(cols, row))
        contract = rd.get("contract")
        if not contract:
            continue

        # Filter out previous-day alerts
        # Multiple date formats exist in the DB:
        #   last_update: "10:28:03" (time-only, from state["Last Update"])
        #   arrival_time: "12-Jun 10:28" (from strftime("%d-%b %H:%M"))
        # The old check lu.startswith("2026-06-12") matched NEITHER format,
        # so ALL of today's alerts were filtered out by State Recovery.
        if today_only:
            lu = str(rd.get("last_update") or rd.get("arrival_time") or "")
            _today_iso = today                              # "2026-06-12"
            _today_dmy = date.today().strftime("%d-%b")    # "12-Jun"
            _today_hm  = True   # time-only format (HH:MM:SS) — ALWAYS today
            if lu:
                _is_today = (lu.startswith(_today_iso) or  # "2026-06-12 ..."
                             lu.startswith(_today_dmy) or  # "12-Jun ..."
                             (len(lu) <= 8 and ":" in lu)) # "10:28:03" — time only = today
                if not _is_today:
                    continue

        rd["Contract"]       = rd.pop("contract")
        rd["Entry"]          = rd.pop("entry", 0)
        rd["Stop Loss"]      = rd.pop("stop_loss", 0)
        rd["Target"]         = rd.pop("target", 0)
        rd["Current Stop Loss"] = rd.pop("current_stop_loss", 0)
        rd["Current Target"] = rd.pop("current_target", 0)
        rd["Current Price"]  = rd.pop("current_price", 0)
        rd["Last Update"]    = rd.pop("last_update", "")
        rd["Action Notes"]   = rd.pop("action_notes", "")
        rd["Arrival Time"]   = rd.pop("arrival_time", "")
        rd["Historical Edge"] = rd.pop("historical_edge", "")
        rd["Exit Reason"]    = rd.pop("exit_reason", "-")
        rd["Exit Price"]     = rd.pop("exit_price", None)
        rd["Exit Time"]      = rd.pop("exit_time", None)
        rd["raw_time"]       = rd.get("raw_time")

        # Restore full state from JSON if available (preserves Entry Snapshot, etc.)
        full_json = rd.pop("full_state_json", None)
        if full_json:
            try:
                import json as _json
                restored = _json.loads(full_json)
                # Merge: use the full state but keep fresh DB scalar values
                restored["Entry"]             = rd.get("Entry", restored.get("Entry"))
                restored["Current Stop Loss"] = rd.get("Current Stop Loss",
                                                        restored.get("Current Stop Loss"))
                restored["Current Price"]     = rd.get("Current Price",
                                                        restored.get("Current Price"))
                restored["Status"]            = rd.get("status", restored.get("Status", "OPEN"))
                rd = restored
            except Exception:
                pass

        alerts[contract] = rd

    return alerts

# ══════════════════════════════════════════════════════════════════════════════
# OPTIONS HELPERS
# ══════════════════════════════════════════════════════════════════════════════
def get_atm_options(underlying_index: str, spot_price: float):
    """
    Returns (ce_symbol, pe_symbol) for the nearest FUTURE expiry ATM strike.
    If no future expiries are found in the local cache, auto-refreshes the
    token map from Angel One's scrip master before trying again.
    """
    underlying_index = underlying_index.upper()
    if "BANK" in underlying_index:
        nfo_prefix, step = "BANKNIFTY", 100
    elif "FIN" in underlying_index:
        nfo_prefix, step = "FINNIFTY", 50
    else:
        nfo_prefix, step = "NIFTY", 50

    data = get_nfo_dropdown_data(nfo_prefix, future_only=True)

    # If no valid future expiries found, refresh token map and retry once
    if not data["expiries"]:
        _log(f"[ATM] No future expiries found for {nfo_prefix} — refreshing token map...")
        refresh_nfo_tokens()
        data = get_nfo_dropdown_data(nfo_prefix, future_only=True)

    if not data["expiries"]:
        _log(f"[ATM] Still no future expiries for {nfo_prefix} after refresh.")
        return None, None

    nearest = data["expiries"][0]
    atm     = int(round(float(spot_price) / step) * step)
    ce_sym  = f"{nfo_prefix}{nearest}{atm}CE"
    pe_sym  = f"{nfo_prefix}{nearest}{atm}PE"
    _log(f"[ATM] {nfo_prefix} spot={spot_price:.0f} → expiry={nearest}, ATM={atm}: {ce_sym} / {pe_sym}")
    return ce_sym, pe_sym

# ── Compatibility shim ─────────────────────────────────────────────────────────
class _ClientShim:
    def login(self) -> bool:
        return _SESSION.get() is not None

client = _ClientShim()

# ══════════════════════════════════════════════════════════════════════════════
# BATCH LIVE PRICE FETCH  — gets multiple symbols in one API round-trip
# ══════════════════════════════════════════════════════════════════════════════

def get_multiple_live_prices(symbol_names: list) -> dict:
    """
    Fetch LTP for a list of symbols in a single getMarketData call.
    Returns {symbol_name: float_ltp or error_str}.

    Much faster than calling get_live_price() N times sequentially —
    avoids N × rate-limiter delays (0.7s each).
    """
    if not symbol_names:
        return {}

    api = _SESSION.get()
    if not api:
        msg = f"Offline — {_CONNECTION_STATUS.get('message','not connected')}"
        return {s: msg for s in symbol_names}

    # Group tokens by exchange
    groups: dict[str, list] = {}      # exch → [token, ...]
    sym_token: dict[str, str] = {}    # token → symbol_name

    for sym in symbol_names:
        info = resolve_symbol_info(sym)
        if not info:
            continue
        exch  = info["exch"]
        token = info["token"]
        groups.setdefault(exch, []).append(token)
        sym_token[token] = sym

    if not groups:
        return {s: "Error: symbol not found" for s in symbol_names}

    result: dict = {}
    try:
        _RATE_LIMITER.acquire()
        resp = api.getMarketData("LTP", groups)
        if resp and resp.get("data") and resp["data"].get("fetched"):
            for entry in resp["data"]["fetched"]:
                token   = str(entry.get("symbolToken", entry.get("token", "")))
                ltp_val = entry.get("ltp")
                sym_nm  = sym_token.get(token)
                if sym_nm and ltp_val is not None:
                    try:
                        result[sym_nm] = float(ltp_val)
                    except (TypeError, ValueError):
                        result[sym_nm] = f"Error: bad ltp value {ltp_val}"
    except Exception as e:
        _log(f"[BatchLTP] getMarketData error: {e}")

    # Fill any misses with individual REST calls
    for sym in symbol_names:
        if sym not in result:
            result[sym] = get_live_price(sym)

    return result


# ══════════════════════════════════════════════════════════════════════════════
# WEBSOCKET LIVE FEED MANAGER  — Angel One SmartWebSocketV2
# Sub-second tick updates for subscribed tokens.
# Falls back to REST if WebSocket unavailable / disconnects.
# ══════════════════════════════════════════════════════════════════════════════

import queue as _queue

class _LiveFeedManager:
    """
    Runs Angel One SmartWebSocket in a background daemon thread.
    Stores latest LTP per symbol in a thread-safe dict.
    Call .start(symbol_list) to subscribe; .get_price(symbol) to read.
    """

    def __init__(self):
        self._prices:   dict  = {}     # symbol_upper → (price float, timestamp float)
        self._tokens:   dict  = {}     # token → symbol_upper
        self._lock            = threading.Lock()
        self._thread:         threading.Thread | None = None
        self._active:   bool  = False
        self._connected: bool = False
        self._ws              = None
        self._ws_available:bool = False
        self._pending_tokens: list = []
        self._requested_symbols: set[str] = set()
        self._last_tick_ts: float = 0.0
        self._instance_id: int = 0
        self._instance_seq: int = 0

        # Check if SmartWebSocketV2 is importable
        try:
            from SmartApi.smartWebSocketV2 import SmartWebSocketV2 as _WSV2
            if hasattr(_WSV2, "_on_close") and not getattr(_WSV2, "_codex_close_patch", False):
                _orig_on_close = _WSV2._on_close

                def _compat_on_close(self, *args, **kwargs):
                    wsapp = args[0] if args else None
                    return _orig_on_close(self, wsapp)

                _WSV2._on_close = _compat_on_close
                _WSV2._codex_close_patch = True
            self._WSClass      = _WSV2
            self._ws_available = True
        except ImportError:
            self._ws_available = False
            _log("[WebSocket] SmartWebSocketV2 not found — using REST polling")

    # ── Public API ─────────────────────────────────────────────────────────────

    def start(self, symbol_names: list) -> bool:
        """Start WebSocket feed for given symbol list. Returns True if started."""
        if not self._ws_available or not SMARTAPI_AVAILABLE:
            return False
        normalized = {str(sym or "").upper() for sym in (symbol_names or []) if str(sym or "").strip()}
        if not normalized:
            return False
        with self._lock:
            previously_requested = set(self._requested_symbols)
            new_symbols = sorted(normalized - previously_requested)
            self._requested_symbols |= normalized
            running = bool(self._active and self._thread is not None and self._thread.is_alive())
            if self._active and not running:
                self._active = False
                self._connected = False
                self._ws = None
        if running:
            if new_symbols:
                self._subscribe_more(new_symbols)
                _log(
                    f"[WSInstance] event=SUBSCRIBE_MORE instance={self._instance_id} "
                    f"added_symbols={len(new_symbols)} total_symbols={len(self._requested_symbols)}"
                )
            return True

        token_list = self._build_token_list(sorted(self._requested_symbols))
        if not token_list:
            return False

        with self._lock:
            self._instance_seq += 1
            self._instance_id = self._instance_seq
            instance_id = self._instance_id
            self._active = True
        self._thread = threading.Thread(
            target=self._run_ws, args=(token_list, instance_id), daemon=True, name=f"AngelWS-{instance_id}"
        )
        self._thread.start()
        _log(
            f"[WSInstance] event=START instance={instance_id} requested_symbols={len(self._requested_symbols)} "
            f"new_symbols={len(new_symbols)}"
        )
        return True

    def stop(self, *, reset_requested: bool = False):
        with self._lock:
            self._active = False
            self._connected = False
            ws = self._ws
            thread = self._thread
            instance_id = self._instance_id
            self._ws = None
            if reset_requested:
                self._requested_symbols.clear()
                self._pending_tokens = []
        if ws:
            try:
                ws.close_connection()
            except Exception as exc:
                _log(f"[WSInstance] event=STOP_ERROR instance={instance_id} reason={type(exc).__name__}:{exc}")
        if thread and thread.is_alive():
            thread.join(timeout=1.0)
        _log(f"[WSInstance] event=STOP instance={instance_id} reset_requested={str(reset_requested).lower()}")

    def get_price(self, symbol: str) -> float | None:
        """Return latest WebSocket price or None if unavailable / stale."""
        with self._lock:
            entry = self._prices.get(symbol.upper())
            if entry is None:
                return None
            price, ts = entry
            return price

    def get_price_age(self, symbol: str) -> float:
        """Return age in seconds of the WebSocket price. 999 = not available."""
        import time as _t
        with self._lock:
            entry = self._prices.get(symbol.upper())
            if entry is None:
                return 999.0
            _, ts = entry
            return _t.time() - ts

    def last_tick_age(self) -> float | None:
        """Return age in seconds of the most recent WS tick across all symbols."""
        with self._lock:
            last_tick_ts = float(getattr(self, "_last_tick_ts", 0.0) or 0.0)
        if last_tick_ts <= 0:
            return None
        return max(0.0, time.time() - last_tick_ts)

    def get_fresh_price(self, symbol: str,
                         max_age_seconds: float = 5.0) -> float | None:
        """
        Return WS price only if it's fresher than max_age_seconds.
        Returns None for stale prices so Phase 3 (REST) takes over.
        During quiet market periods (pre-open, lunch), allow 30s before REST.
        """
        import time as _t
        with self._lock:
            entry = self._prices.get(symbol.upper())
            if entry is None:
                return None
            price, ts = entry
            age = _t.time() - ts
            return price if age <= max_age_seconds else None

    def get_price_or_rest(self, symbol: str) -> object:
        """WebSocket price if available, else REST LTP call."""
        ws_price = self.get_price(symbol)
        if ws_price is not None:
            return ws_price
        return get_live_price(symbol)

    def is_running(self) -> bool:
        return self._active and (self._thread is not None) and self._thread.is_alive()

    def is_connected(self) -> bool:
        return bool(self._connected and self.is_running())

    def get_requested_symbols(self) -> list[str]:
        with self._lock:
            return sorted(self._requested_symbols)

    def get_subscription_snapshot(self, symbol: str) -> dict:
        sym = str(symbol or "").strip().upper()
        if not sym:
            return {}
        info = resolve_symbol_info(sym) or {}
        token = str(info.get("token", "") or "")
        with self._lock:
            entry = self._prices.get(sym)
            requested = sym in self._requested_symbols
            tracked = token in self._tokens if token else False
            connected = bool(self._connected and self._active and self._thread is not None and self._thread.is_alive())
        tick_ts = None
        age_sec = None
        if entry is not None:
            _, ts = entry
            tick_ts = datetime.fromtimestamp(float(ts)).isoformat(timespec="seconds")
            age_sec = max(0.0, time.time() - float(ts))
        return {
            "contract": sym,
            "token": token,
            "requested": requested,
            "subscribed": tracked and connected,
            "connected": connected,
            "last_ws_tick_at": tick_ts,
            "ws_tick_age": age_sec,
            "is_running": bool(self._active and self._thread is not None and self._thread.is_alive()),
        }

    def get_subscription_snapshots(self, symbol_names: list[str]) -> dict[str, dict]:
        return {
            str(symbol or "").strip().upper(): self.get_subscription_snapshot(symbol)
            for symbol in (symbol_names or [])
            if str(symbol or "").strip()
        }

    # ── Internal ───────────────────────────────────────────────────────────────

    def _build_token_list(self, symbol_names: list) -> list:
        """Convert symbol names to Angel One exchange-token format."""
        groups: dict[str, list] = {}   # exch_code → [token, ...]
        _EXCH_CODE = {"NSE": 1, "BSE": 3, "NFO": 2, "MCX": 5}
        for sym in symbol_names:
            info = resolve_symbol_info(sym)
            if not info:
                continue
            exch  = info["exch"]
            token = info["token"]
            code  = _EXCH_CODE.get(exch, 1)
            groups.setdefault(str(code), []).append(token)
            with self._lock:
                self._tokens[token] = sym.upper()
        return [{"exchangeType": int(k), "tokens": v} for k, v in groups.items()]

    def _subscribe_more(self, symbol_names: list):
        """Add more symbols to an already-running WebSocket subscription."""
        token_list = self._build_token_list(symbol_names)
        if not token_list:
            return
        # Update pending so reconnect will include these too
        existing = getattr(self, "_pending_tokens", [])
        merged = existing + [t for t in token_list if t not in existing]
        self._pending_tokens = merged
        # Subscribe now if connection is alive
        if self._ws is not None:
            try:
                self._ws.subscribe("live_feed", 1, token_list)
            except Exception as e:
                _log(f"[WebSocket] subscribe_more error (will retry on reconnect): {e}")

    def _on_data(self, wsapp, message):
        """Callback: called for every tick from Angel One."""
        try:
            token = str(message.get("token", ""))
            ltp   = message.get("last_traded_price") or message.get("ltp")
            if token and ltp is not None:
                sym = self._tokens.get(token, "")
                if sym:
                    # ── Paise → Rupee conversion ─────────────────────────────
                    # AngelOne SmartWebSocketV2 ALWAYS sends last_traded_price
                    # in PAISE (smallest denomination).  Always divide by 100.
                    #
                    # Previous bug: only divided when raw > 1_000_000.
                    # This worked for indices (₹23,126 → 2,312,635 paise > 1M)
                    # but BROKE options (₹153.40 → 15,340 paise < 1M) which
                    # were stored as 15,340 instead of 153.40.  Portfolio MTM
                    # then computed (15,340 − 164.25) × 75 = ₹11 lakh P&L.
                    price = float(ltp) / 100

                    with self._lock:
                        self._prices[sym] = (price, __import__("time").time())
                    self._last_tick_ts = time.time()

                    # Update candle cache with live tick — no API call needed
                    try:
                        update_cache_tick(sym, price)
                    except Exception:
                        pass
        except Exception:
            pass

    def _on_error(self, wsapp, error):
        self._connected = False
        _SESSION.report_auth_failure(error, source="WebSocket", operation="ws_error")
        _log(f"[WebSocket] Error: {error}")

    def _on_close(self, wsapp, close_status_code=None, close_msg=None, *args):
        self._connected = False
        self._ws = None
        _log(
            f"[WSInstance] event=CLOSE instance={self._instance_id} code={close_status_code} "
            f"msg={close_msg} extra_args={len(args)} "
            f"required_symbols={sum(len(g.get('tokens', [])) for g in getattr(self, '_pending_tokens', []))}"
        )

    def _on_open(self, wsapp):
        """Called by SmartWebSocketV2 AFTER the connection is established.
        Subscribe tokens HERE — not before connect() — because the internal
        wsapp.send() called inside subscribe() is None until the socket opens.
        'NoneType has no attribute send' is caused by subscribing before open.
        """
        _log("[WebSocket] Connection opened — subscribing tokens")
        self._connected = True
        tokens = getattr(self, "_pending_tokens", [])
        if tokens:
            try:
                self._ws.subscribe("live_feed", 1, tokens)
                _log(f"[WSInstance] event=SUBSCRIBED instance={self._instance_id} tokens={sum(len(g['tokens']) for g in tokens)}")
            except Exception as e:
                _log(f"[WebSocket] subscribe in on_open failed: {e}")

    def _run_ws(self, token_list: list, instance_id: int):
        """Background thread: runs the WebSocket event loop.

        Critical: create a FRESH asyncio event loop for this thread.
        Streamlit's asyncio event loop closes between reruns. If the WebSocket
        thread uses the same (closed) loop, it raises:
          RuntimeError: Event loop is closed
        which propagates through call_soon_threadsafe back to Streamlit's
        script runner and crashes the whole page.
        """
        import time as _time
        import asyncio as _asyncio

        # ── Isolate this thread's event loop from Streamlit's loop ──────────
        # Fixes: RuntimeError: Event loop is closed (Python 3.10+ on Windows)
        # ProactorEventLoop (Windows default) is incompatible with websockets.
        # SelectorEventLoop is compatible with all WebSocket implementations.
        try:
            if sys.platform == "win32":
                _policy = asyncio.WindowsSelectorEventLoopPolicy()
                _loop = _policy.new_event_loop()
            else:
                _loop = asyncio.new_event_loop()
            asyncio.set_event_loop(_loop)
        except Exception:
            try:
                _loop = asyncio.new_event_loop()
                asyncio.set_event_loop(_loop)
            except Exception:
                pass

        self._pending_tokens = token_list   # _on_open will subscribe these

        retry_count = 0
        while self._active and retry_count < 5:
            try:
                api = _SESSION.get()
                if not api:
                    _time.sleep(10)
                    continue

                auth_token = getattr(_SESSION, "_auth_token", None)
                feed_token = getattr(_SESSION, "_feed_token", None)
                if not auth_token or not feed_token:
                    _log("[WebSocket] Auth/feed token not stored — falling back to REST")
                    break

                ws = self._WSClass(
                    auth_token, API_KEY, CLIENT_ID, feed_token,
                    max_retry_attempt=3
                )
                ws.on_open  = self._on_open   # subscribe happens inside on_open
                ws.on_data  = self._on_data
                ws.on_error = self._on_error
                ws.on_close = self._on_close
                self._ws    = ws
                _log(f"[WSInstance] event=CONNECT instance={instance_id} retry={retry_count}")

                # connect() blocks until disconnected; _on_open fires once connected
                ws.connect()

            except RuntimeError as e:
                if "closed" in str(e).lower() or "loop" in str(e).lower():
                    # Streamlit's event loop closed — create a new one and continue
                    try:
                        _loop = _asyncio.new_event_loop()
                        _asyncio.set_event_loop(_loop)
                    except Exception:
                        pass
                    _log("[WebSocket] Event loop reset after close — retrying")
                else:
                    _log(f"[WSInstance] event=THREAD_ERROR instance={instance_id} retry={retry_count} reason={type(e).__name__}:{e}")
            except Exception as e:
                _log(f"[WSInstance] event=THREAD_ERROR instance={instance_id} retry={retry_count} reason={type(e).__name__}:{e}")
            finally:
                retry_count += 1
                if self._active:
                    _time.sleep(min(5 * retry_count, 30))

        _log(f"[WSInstance] event=THREAD_EXIT instance={instance_id} retries={retry_count}")
        self._active = False
        self._connected = False


LIVE_FEED = _LiveFeedManager()


def start_websocket_for_symbols(symbol_names: list) -> bool:
    """Public helper — start WebSocket feed for a list of symbols."""
    return LIVE_FEED.start(symbol_names)


def get_fast_live_price(symbol: str) -> object:
    """WebSocket price if WS running, else REST. Best of both worlds."""
    return LIVE_FEED.get_price_or_rest(symbol)

# ── Identity stamp: printed at import time so you can confirm the RIGHT file ──
_THIS_FILE = os.path.abspath(__file__)
print(f"[api_helper] Loaded from: {_THIS_FILE}")
print(f"[api_helper] SMARTAPI_AVAILABLE={SMARTAPI_AVAILABLE}, "
      f"CLIENT_ID={mask_secret(CLIENT_ID, placeholder='(NOT SET)')}, "
      f"API_KEY={mask_secret(API_KEY, placeholder='(NOT SET)')}")


def force_reconnect(error_or_response=None, *, source: str = "manual", operation: str = "broker_reconnect"):
    """Diagnose broker authentication and preserve or reauthenticate accordingly."""
    result = _SESSION.diagnose_reconnect(
        source=source,
        operation=operation,
        error_or_response=error_or_response,
    )
    if result.get("classification") == "AUTH_INVALID":
        try:
            LIVE_FEED.stop(reset_requested=False)
        except Exception:
            pass
        _CIRCUIT.record_success()
    _log(
        f"[BrokerSession] RECONNECT_RESULT action={result.get('action')} "
        f"classification={result.get('classification')} message={result.get('message')}"
    )
    return result


# ══════════════════════════════════════════════════════════════════════════════
# EXECUTION ENGINE — Auto-exit for Guardian Authority Mode
# Converts a Guardian EXIT recommendation into a real AngelOne SELL order.
# ══════════════════════════════════════════════════════════════════════════════

def execute_market_exit(contract: str, lots: int = 1,
                         lot_size: int = 75,
                         entry_price: float = 0.0,
                         exit_price: float = 0.0,
                         reason: str = "") -> dict:
    """
    Place a SELL MARKET order to exit an options position.

    This is the missing link between:
      Guardian Bot (generates EXIT recommendation)
      → Execution Engine  ← YOU ARE HERE
      → Broker Order (AngelOne placeOrder)

    Parameters
    ----------
    contract     : Full trading symbol, e.g. "NIFTY09JUN2623400CE"
    lots         : Number of lots to exit
    lot_size     : Units per lot (NIFTY=75, BANKNIFTY=15)
    entry_price  : v79: optional, for richer log lines only (entry/exit/P&L
                   visible directly in the log instead of needing to cross-
                   reference the Alert Log separately for every exit).
    exit_price   : v79: optional, same purpose as entry_price above.
    reason       : v79: optional, e.g. "EXIT_DECAY" / "Authority Mode" / "Manual".

    Returns
    -------
    {
      "success":  bool,
      "order_id": str,      # AngelOne orderid on success
      "price":    float,    # execution price (if available)
      "error":    str,      # error message on failure
    }
    """
    api = _SESSION.get()
    if api is None:
        return {"success": False, "error": "Not logged in — call login() first",
                "order_id": "", "price": 0}

    # Resolve AngelOne symbol token
    info = resolve_symbol_info(contract)
    if not info:
        return {"success": False, "error": f"Could not resolve token for {contract}",
                "order_id": "", "price": 0}

    trading_symbol = info.get("trading_symbol", contract)
    token          = info.get("symbol_token", "")
    exchange       = info.get("exchange", "NFO")
    qty            = lots * lot_size

    # v79: build the "entry=.. exit=.. P&L=.." suffix once, used by both the
    # paper-mode and live-mode log lines below. Blank if prices weren't passed
    # (keeps older callers that don't pass entry/exit working unchanged).
    _trade_detail = f" | lots={lots}x{lot_size}"
    if entry_price > 0:
        _trade_detail += f" | entry=₹{entry_price:.2f}"
    if exit_price > 0:
        _trade_detail += f" | exit=₹{exit_price:.2f}"
    if entry_price > 0 and exit_price > 0:
        _pnl_pct_det = (exit_price - entry_price) / entry_price * 100
        _pnl_rs_det  = (exit_price - entry_price) * qty
        _trade_detail += f" | P&L={_pnl_pct_det:+.2f}% (₹{_pnl_rs_det:+,.0f})"
    if reason:
        _trade_detail += f" | reason={reason}"

    order_params = {
        "variety":          "NORMAL",
        "tradingsymbol":    trading_symbol,
        "symboltoken":      str(token),
        "transactiontype":  "SELL",
        "exchange":         exchange,
        "ordertype":        "MARKET",
        "producttype":      "INTRADAY",
        "duration":         "DAY",
        "quantity":         str(qty),
        "price":            "0",
        "triggerprice":     "0",
    }

    # ── Paper Trading guard — MUST come before any broker call ──────────────
    # If in paper mode: simulate success without touching AngelOne.
    # This protects the user if the toggle is on Paper but execution was called.
    if is_paper_trading():
        _log(f"[Execution] 🗒️ PAPER MODE — simulated SELL for {trading_symbol} "
             f"(qty={qty}){_trade_detail} — no real order sent to broker")
        return {
            "success":    True,
            "order_id":   "PAPER-SIM",
            "price":      0.0,
            "error":      "",
            "paper_mode": True,
        }

    try:
        _log(f"[Execution] 📊 LIVE MODE — Placing SELL MARKET | {trading_symbol} | qty={qty}{_trade_detail}")
        resp, err = _safe_call(api.placeOrder, order_params,
                                context=f"exit_order_{trading_symbol}")
        if err:
            _log(f"[Execution] Order FAILED: {err}")
            return {"success": False, "error": str(err), "order_id": "", "price": 0}

        if resp and isinstance(resp, dict):
            # AngelOne returns {"status": True, "data": {"orderid": "..."}}
            if resp.get("status") or resp.get("message") == "SUCCESS":
                order_id = ""
                if isinstance(resp.get("data"), dict):
                    order_id = resp["data"].get("orderid", "")
                _log(f"[Execution] EXIT ORDER PLACED ✅ {trading_symbol} | id={order_id}")
                return {"success": True, "order_id": order_id, "price": 0, "error": ""}
            else:
                msg = resp.get("message", str(resp))
                _log(f"[Execution] Order rejected: {msg}")
                return {"success": False, "error": msg, "order_id": "", "price": 0}

        return {"success": False, "error": f"Unexpected response: {resp}", "order_id": "", "price": 0}

    except Exception as e:
        _log(f"[Execution] Exception: {e}")
        return {"success": False, "error": str(e), "order_id": "", "price": 0}


# ══════════════════════════════════════════════════════════════════════════════
# CANDLE CACHE — single source of truth for OHLCV data
#
# Architecture (from reviewer):
#   History Loader → Local Candle Cache → Live Tick Feed → Indicators
#
# Rules:
#   1. Load from DB (fast) or API (slow, once) at market open / first access.
#   2. WebSocket ticks update only the latest in-progress candle (close/high/low).
#   3. API fetches only when _needs_new_candle() detects a candle has closed.
#   4. ALL modules call get_cached_df() instead of get_data_from_db() directly.
# ══════════════════════════════════════════════════════════════════════════════

_CANDLE_CACHE: dict = {}          # (symbol, tf) → pd.DataFrame
_CANDLE_CACHE_LOCK = threading.RLock()
_CACHE_LOADED: dict = {}          # (symbol, tf) → datetime of last DB/API load


_CANDLE_SNAPSHOTS: dict = {}      # (symbol, tf) -> authoritative published snapshot
_CANDLE_SNAPSHOT_LOCK = threading.RLock()
_CANDLE_PIPELINE_LOG_STATE: dict = {}
_CANDLE_FETCH_STATE: dict = {}
EXPECTED_FEED_CANDLE_MODE = "CURRENT_BUCKET"
BROKER_CANDLE_GRACE_SEC = 90
DEGRADED_LAG_BARS = 1
STALE_LAG_BARS = 1
STRATEGY_SYNC_VERSION = "strategy_sync_async_session_aware_20260708"
_RECOVERY_STATE_LOCK = threading.RLock()
_RECOVERY_STATE: dict = {}
_RECOVERY_EXECUTOR = None
_RECOVERY_EXECUTOR_LOCK = threading.Lock()


def _candle_key(symbol: str, timeframe_key: str) -> tuple[str, str]:
    return ((symbol or "").upper().strip(), str(timeframe_key or "5m"))


def _normalize_candle_df(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])

    out = df.copy()
    if "timestamp" in out.columns:
        out["timestamp"] = pd.to_datetime(out["timestamp"], errors="coerce")
        out = out.dropna(subset=["timestamp"])
        out = out.set_index("timestamp")
    else:
        out.index = pd.to_datetime(out.index, errors="coerce")
        out = out[~out.index.isna()]

    try:
        if getattr(out.index, "tz", None) is None:
            out.index = out.index.tz_localize("Asia/Kolkata")
        else:
            out.index = out.index.tz_convert("Asia/Kolkata")
    except Exception:
        pass

    out = out[~out.index.duplicated(keep="last")].sort_index()
    return out


def _merge_candle_frames(existing_df: pd.DataFrame, incoming_df: pd.DataFrame) -> pd.DataFrame:
    frames = []
    norm_existing = _normalize_candle_df(existing_df)
    norm_incoming = _normalize_candle_df(incoming_df)
    if not norm_existing.empty:
        frames.append(norm_existing)
    if not norm_incoming.empty:
        frames.append(norm_incoming)
    if not frames:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    merged = pd.concat(frames, axis=0)
    merged = merged[~merged.index.duplicated(keep="last")].sort_index()
    return merged


def _write_history_table(symbol_name: str, info: dict, timeframe_key: str, df: pd.DataFrame) -> None:
    norm = _normalize_candle_df(df).reset_index()
    norm["symbol"] = str(symbol_name).upper()
    conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
    try:
        table_name = f"history_{info['token']}_{timeframe_key}"
        norm.to_sql(table_name, conn, if_exists="replace", index=False)
    finally:
        conn.close()


def _classify_history_fetch_coverage(
    df: pd.DataFrame,
    timeframe_key: str,
    *,
    now_ts=None,
) -> str:
    norm = _normalize_candle_df(df)
    if norm.empty:
        return "EMPTY"

    latest_ts = norm.index[-1]
    now_stamp = pd.Timestamp(now_ts) if now_ts is not None else pd.Timestamp.now(tz="Asia/Kolkata")
    phase = _market_phase(now_stamp)
    expected_feed = _expected_latest_feed_candle_ts(timeframe_key, now_ts=now_stamp, feed_mode=EXPECTED_FEED_CANDLE_MODE)
    expected_session_final = _expected_session_final_feed_ts(timeframe_key, now_stamp.date(), feed_mode=EXPECTED_FEED_CANDLE_MODE)

    if phase == "OPEN":
        if expected_feed is not None and latest_ts >= expected_feed:
            return "COMPLETE_CURRENT_COVERAGE"
        if latest_ts.date() == now_stamp.date():
            return "PARTIAL_COVERAGE"
        return "OLD_ONLY_COVERAGE"

    if expected_session_final is not None and latest_ts >= expected_session_final:
        return "COMPLETE_CURRENT_COVERAGE"
    if latest_ts.date() == now_stamp.date():
        return "PARTIAL_COVERAGE"
    return "OLD_ONLY_COVERAGE"


def _candle_age_seconds(ts) -> float | None:
    if ts is None or pd.isna(ts):
        return None
    try:
        stamp = pd.Timestamp(ts)
        now = pd.Timestamp.now(tz=stamp.tz) if stamp.tzinfo else pd.Timestamp.now()
        return max(0.0, float((now - stamp).total_seconds()))
    except Exception:
        return None


def _timeframe_seconds(timeframe_key: str) -> int:
    return {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "1H": 3600}.get(timeframe_key, 300)


def _recovery_default_state() -> dict:
    return {
        "status": "IDLE",
        "in_flight": False,
        "attempt_count": 0,
        "started_at": None,
        "completed_at": None,
        "last_error": "",
        "next_retry_at": None,
        "last_success_at": None,
        "last_requested_at": None,
        "before_latest": None,
        "after_latest": None,
        "generation": 0,
    }


def _get_recovery_executor():
    global _RECOVERY_EXECUTOR
    with _RECOVERY_EXECUTOR_LOCK:
        if _RECOVERY_EXECUTOR is None:
            _RECOVERY_EXECUTOR = ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="candle_recovery",
            )
        return _RECOVERY_EXECUTOR


def _get_recovery_state(key: tuple[str, str]) -> dict:
    with _RECOVERY_STATE_LOCK:
        state = dict(_recovery_default_state())
        state.update(_RECOVERY_STATE.get(key, {}))
        return state


def _update_recovery_state(key: tuple[str, str], **updates) -> dict:
    with _RECOVERY_STATE_LOCK:
        state = dict(_recovery_default_state())
        state.update(_RECOVERY_STATE.get(key, {}))
        state.update(updates)
        _RECOVERY_STATE[key] = state
        return dict(state)


def _recovery_backoff_seconds(attempt_count: int) -> int:
    return min(30 * (2 ** max(0, int(attempt_count or 1) - 1)), 300)


def _market_phase(now_ts=None) -> str:
    now = pd.Timestamp(now_ts or datetime.now())
    if now.tzinfo is None:
        now = now.tz_localize("Asia/Kolkata")
    else:
        now = now.tz_convert("Asia/Kolkata")

    if now.weekday() >= 5:
        return "WEEKEND"

    open_ts = now.normalize() + pd.Timedelta(hours=9, minutes=15)
    close_ts = now.normalize() + pd.Timedelta(hours=15, minutes=30)
    if now < open_ts:
        return "PREOPEN"
    if now >= close_ts:
        return "POSTCLOSE"
    return "OPEN"


def _normalize_market_timestamp(value) -> pd.Timestamp | None:
    if value is None or pd.isna(value):
        return None
    try:
        ts = pd.Timestamp(value)
        if ts.tzinfo is None:
            return ts.tz_localize("Asia/Kolkata")
        return ts.tz_convert("Asia/Kolkata")
    except Exception:
        return None


def _previous_trading_day(day_value) -> date:
    day = pd.Timestamp(day_value).date() if not isinstance(day_value, date) else day_value
    while True:
        day = day - timedelta(days=1)
        if day.weekday() < 5:
            return day


def _expected_session_final_feed_ts(
    timeframe_key: str,
    session_day,
    *,
    feed_mode: str = EXPECTED_FEED_CANDLE_MODE,
) -> pd.Timestamp | None:
    try:
        session_ts = pd.Timestamp(session_day)
        if session_ts.tzinfo is not None:
            session_ts = session_ts.tz_convert("Asia/Kolkata")
        session_day = session_ts.date()
        close_ts = pd.Timestamp(
            datetime.combine(session_day, datetime.min.time()) + timedelta(hours=15, minutes=30),
            tz="Asia/Kolkata",
        )
        return _expected_latest_feed_candle_ts(
            timeframe_key,
            now_ts=close_ts,
            feed_mode=feed_mode,
        )
    except Exception:
        return None


def _expected_latest_feed_candle_ts(
    timeframe_key: str,
    *,
    now_ts=None,
    feed_mode: str = EXPECTED_FEED_CANDLE_MODE,
) -> pd.Timestamp | None:
    try:
        now = pd.Timestamp(now_ts or datetime.now())
        if now.tzinfo is None:
            now = now.tz_localize("Asia/Kolkata")
        else:
            now = now.tz_convert("Asia/Kolkata")

        if now.weekday() >= 5:
            return None

        open_ts = now.normalize() + pd.Timedelta(hours=9, minutes=15)
        close_ts = now.normalize() + pd.Timedelta(hours=15, minutes=30)
        if now < open_ts:
            return None

        seconds = _timeframe_seconds(timeframe_key)
        if seconds <= 0:
            return None

        if now >= close_ts:
            effective_now = close_ts - pd.Timedelta(microseconds=1)
        else:
            effective_now = now

        elapsed = float((effective_now - open_ts).total_seconds())
        if elapsed < 0:
            return None

        bucket = int(elapsed // seconds)
        current_bucket = open_ts + pd.Timedelta(seconds=bucket * seconds)

        if feed_mode == "CURRENT_BUCKET":
            return current_bucket
        if feed_mode == "COMPLETED_ONLY":
            completed = current_bucket - pd.Timedelta(seconds=seconds)
            return completed if completed >= open_ts else None
        raise ValueError(f"Unsupported feed_mode: {feed_mode}")
    except Exception:
        return None


def _classify_candle_health(
    latest_ts,
    timeframe_key: str,
    *,
    now_ts=None,
    fetch_failed: bool = False,
    publication_failed: bool = False,
) -> dict:
    phase = _market_phase(now_ts=now_ts)
    now = _normalize_market_timestamp(now_ts or datetime.now())
    latest = _normalize_market_timestamp(latest_ts)
    expected_latest = _expected_latest_feed_candle_ts(timeframe_key, now_ts=now_ts)
    lag_tolerance_sec = BROKER_CANDLE_GRACE_SEC
    timeframe_sec = max(_timeframe_seconds(timeframe_key), 300)
    stale_after_sec = max(timeframe_sec * STALE_LAG_BARS, 300) + BROKER_CANDLE_GRACE_SEC
    session_final_ts = None

    if phase == "POSTCLOSE" and now is not None:
        session_final_ts = _expected_session_final_feed_ts(timeframe_key, now.date())
    elif phase in {"PREOPEN", "WEEKEND"} and now is not None:
        session_final_ts = _expected_session_final_feed_ts(timeframe_key, _previous_trading_day(now.date()))

    if fetch_failed:
        return {
            "input_status": "FETCH_FAILED",
            "recovery_status": "RECOVERY_FAILED",
            "expected_latest_feed_ts": expected_latest,
            "expected_session_final_ts": session_final_ts,
            "lag_sec": None,
            "block_alerts": True,
            "lag_tolerance_sec": lag_tolerance_sec,
            "stale_after_sec": stale_after_sec,
            "market_phase": phase,
        }
    if publication_failed:
        return {
            "input_status": "CACHE_PUBLICATION_FAILED",
            "recovery_status": "RECOVERY_FAILED",
            "expected_latest_feed_ts": expected_latest,
            "expected_session_final_ts": session_final_ts,
            "lag_sec": None,
            "block_alerts": True,
            "lag_tolerance_sec": lag_tolerance_sec,
            "stale_after_sec": stale_after_sec,
            "market_phase": phase,
        }

    if latest is None:
        if phase != "OPEN":
            return {
                "input_status": "NO_DATA",
                "recovery_status": "IDLE",
                "expected_latest_feed_ts": expected_latest,
                "expected_session_final_ts": session_final_ts,
                "lag_sec": None,
                "block_alerts": True,
                "lag_tolerance_sec": lag_tolerance_sec,
                "stale_after_sec": stale_after_sec,
                "market_phase": phase,
            }
        return {
            "input_status": "NO_DATA",
            "recovery_status": "IDLE",
            "expected_latest_feed_ts": expected_latest,
            "expected_session_final_ts": session_final_ts,
            "lag_sec": None,
            "block_alerts": True,
            "lag_tolerance_sec": lag_tolerance_sec,
            "stale_after_sec": stale_after_sec,
            "market_phase": phase,
        }

    lag_sec = None
    if phase == "OPEN":
        if expected_latest is not None:
            lag_sec = max(0.0, float((expected_latest - latest).total_seconds()))
        else:
            lag_sec = _candle_age_seconds(latest)

        if lag_sec is None or lag_sec <= lag_tolerance_sec:
            status = "HEALTHY"
            block = False
        elif lag_sec <= stale_after_sec:
            status = "DEGRADED_LAG"
            block = False
        else:
            status = "STALE"
            block = True

        return {
            "input_status": status,
            "recovery_status": "IDLE",
            "expected_latest_feed_ts": expected_latest,
            "expected_session_final_ts": session_final_ts,
            "lag_sec": lag_sec,
            "block_alerts": block,
            "lag_tolerance_sec": lag_tolerance_sec,
            "stale_after_sec": stale_after_sec,
            "market_phase": phase,
        }

    if session_final_ts is not None:
        lag_sec = max(0.0, float((session_final_ts - latest).total_seconds()))
        if lag_sec <= lag_tolerance_sec:
            if phase == "POSTCLOSE":
                status = "MARKET_CLOSED"
            elif phase == "PREOPEN":
                status = "PREOPEN_READY"
            else:
                status = "PREVIOUS_SESSION_COMPLETE"
            return {
                "input_status": status,
                "recovery_status": "IDLE",
                "expected_latest_feed_ts": expected_latest,
                "expected_session_final_ts": session_final_ts,
                "lag_sec": lag_sec,
                "block_alerts": True,
                "lag_tolerance_sec": lag_tolerance_sec,
                "stale_after_sec": stale_after_sec,
                "market_phase": phase,
            }

    status = "STALE" if session_final_ts is not None else "NO_DATA"

    return {
        "input_status": status,
        "recovery_status": "IDLE",
        "expected_latest_feed_ts": expected_latest,
        "expected_session_final_ts": session_final_ts,
        "lag_sec": lag_sec,
        "block_alerts": True,
        "lag_tolerance_sec": lag_tolerance_sec,
        "stale_after_sec": stale_after_sec,
        "market_phase": phase,
    }


def _publish_candle_snapshot(
    symbol: str,
    timeframe_key: str,
    df: pd.DataFrame,
    *,
    source: str,
    status: str = "HEALTHY",
    recovery_status: str = "IDLE",
    recovery_attempt_count: int | None = None,
    verify_latest=None,
) -> dict:
    key = _candle_key(symbol, timeframe_key)
    norm = _normalize_candle_df(df)
    latest_ts = norm.index[-1] if not norm.empty else None
    age_sec = _candle_age_seconds(latest_ts)

    with _CANDLE_SNAPSHOT_LOCK:
        previous = _CANDLE_SNAPSHOTS.get(key, {})
        prev_latest = previous.get("latest_candle_ts")
        prev_rows = previous.get("rows", -1)
        prev_close = previous.get("last_close")
        last_close = float(norm["close"].iloc[-1]) if (not norm.empty and "close" in norm.columns) else None
        candle_changed = (
            previous == {}
            or prev_rows != len(norm)
            or str(prev_latest) != str(latest_ts)
        )
        tick_changed = candle_changed or prev_close != last_close
        candle_generation = int(previous.get("candle_generation", previous.get("generation", 0)) or 0) + (1 if candle_changed else 0)
        tick_generation = int(previous.get("tick_generation", previous.get("generation", 0)) or 0) + (1 if tick_changed else 0)
        snapshot = {
            "symbol": key[0],
            "timeframe": key[1],
            "dataframe": norm,
            "generation": candle_generation,
            "candle_generation": candle_generation,
            "tick_generation": tick_generation,
            "updated_at": datetime.now(),
            "latest_candle_ts": latest_ts,
            "rows": len(norm),
            "last_close": last_close,
            "status": status,
            "recovery_status": recovery_status,
            "recovery_attempt_count": int(recovery_attempt_count or previous.get("recovery_attempt_count", 0) or 0),
            "source": source,
            "age_sec": age_sec,
            "cache_id": id(_CANDLE_SNAPSHOTS),
            "legacy_cache_id": id(_CANDLE_CACHE),
            "verify_latest": verify_latest,
        }
        _CANDLE_SNAPSHOTS[key] = snapshot

    with _CANDLE_CACHE_LOCK:
        _CANDLE_CACHE[key] = norm
        _CACHE_LOADED[key] = datetime.now()

    last_log = _CANDLE_PIPELINE_LOG_STATE.get(("write", key), {})
    should_log = (
        candle_changed
        or previous.get("source") != source
        or previous.get("status") != status
        or previous.get("recovery_status") != recovery_status
        or (time.time() - float(last_log.get("ts", 0) or 0)) > (180 if source == "ws_tick" else 60)
    )
    if should_log:
        _CANDLE_PIPELINE_LOG_STATE[("write", key)] = {
            "ts": time.time(),
            "candle_generation": candle_generation,
            "tick_generation": tick_generation,
        }
        _log(
            f"[CacheWrite] symbol={key[0]} tf={key[1]} rows={len(norm)} latest={latest_ts} "
            f"candle_generation={candle_generation} tick_generation={tick_generation} "
            f"source={source} status={status} recovery={recovery_status} cache_id={id(_CANDLE_SNAPSHOTS)}"
        )

    return snapshot


def _load_snapshot_from_db(symbol: str, timeframe_key: str, *, source: str) -> dict:
    df = get_data_from_db(symbol, timeframe_key=timeframe_key)
    return _publish_candle_snapshot(symbol, timeframe_key, df, source=source)


def get_candle_snapshot(symbol: str, timeframe_key: str = "5m", *, source: str = "snapshot_read") -> dict:
    key = _candle_key(symbol, timeframe_key)
    with _CANDLE_SNAPSHOT_LOCK:
        snapshot = _CANDLE_SNAPSHOTS.get(key)
        if snapshot:
            out = dict(snapshot)
            out["dataframe"] = snapshot["dataframe"].copy()
            return out
    return _load_snapshot_from_db(symbol, timeframe_key, source=source)


def _public_recovery_status(state: dict, health: dict) -> str:
    status = str(state.get("status") or "IDLE")
    input_status = str(health.get("input_status") or "UNKNOWN")
    if health.get("market_phase") != "OPEN" and health.get("input_status") in {"MARKET_CLOSED", "PREOPEN_READY", "PREVIOUS_SESSION_COMPLETE"}:
        return "IDLE"
    completed_at = state.get("completed_at")
    if status == "RECOVERED":
        try:
            if completed_at and (datetime.now() - completed_at).total_seconds() <= 15:
                return "RECOVERED"
        except Exception:
            return "RECOVERED"
        return "IDLE"
    if input_status == "HEALTHY":
        return "IDLE"
    if input_status == "DEGRADED_LAG" and status in {"FETCH_FAILED", "CACHE_PUBLICATION_FAILED", "RECOVERY_FAILED", "IDLE"}:
        try:
            if completed_at and (datetime.now() - completed_at).total_seconds() <= 15 and status != "IDLE":
                return status
        except Exception:
            if status != "IDLE":
                return status
        return "BROKER_CANDLE_LAG"
    if health.get("input_status") == "HEALTHY" and status == "IDLE":
        return "IDLE"
    return status


def _run_candle_recovery_job(
    symbol: str,
    timeframe_key: str,
    *,
    days: int,
    attempt: int,
    reader: str,
) -> None:
    key = _candle_key(symbol, timeframe_key)
    _update_recovery_state(key, status="SYNCING")
    snapshot_before = get_candle_snapshot(symbol, timeframe_key, source=f"{reader}:recovery_before")
    before_latest = snapshot_before.get("latest_candle_ts")
    _log(f"[SyncRecovery] event=START symbol={key[0]} tf={key[1]} attempt={attempt} before_latest={before_latest}")

    ok = False
    msg = ""
    try:
        ok, msg = fetch_and_save_historical_data(symbol, timeframe_key=timeframe_key, days=days)
    except Exception as exc:
        ok = False
        msg = f"{type(exc).__name__}: {exc}"
        _log(f"[SyncRecovery] event=FAILED symbol={key[0]} tf={key[1]} attempt={attempt} error={msg}")

    snapshot_after = get_candle_snapshot(symbol, timeframe_key, source=f"{reader}:recovery_after")
    after_latest = snapshot_after.get("latest_candle_ts")
    after_coverage = _classify_history_fetch_coverage(snapshot_after.get("dataframe"), timeframe_key)
    after_health_preview = _classify_candle_health(
        after_latest,
        timeframe_key,
        fetch_failed=not ok,
        publication_failed=False,
    )
    publication_failed = bool(
        ok
        and (
            snapshot_after.get("dataframe") is None
            or snapshot_after["dataframe"].empty
            or after_health_preview["input_status"] in {"STALE", "NO_DATA"}
        )
    )
    health = _classify_candle_health(
        after_latest,
        timeframe_key,
        fetch_failed=not ok,
        publication_failed=publication_failed,
    )
    now_dt = datetime.now()

    if ok and health["input_status"] in ("HEALTHY", "DEGRADED_LAG"):
        generation = int(snapshot_after.get("generation", 0) or 0)
        _update_recovery_state(
            key,
            status="RECOVERED",
            in_flight=False,
            completed_at=now_dt,
            last_success_at=now_dt,
            next_retry_at=None,
            last_error="",
            after_latest=after_latest,
            generation=generation,
        )
        _log(
            f"[SyncRecovery] event=SUCCESS symbol={key[0]} tf={key[1]} attempt={attempt} "
            f"before_latest={before_latest} after_latest={after_latest} generation={generation} coverage={after_coverage}"
        )
        return

    if not ok:
        failure_status = "FETCH_FAILED"
    elif publication_failed:
        failure_status = "CACHE_PUBLICATION_FAILED"
    else:
        failure_status = "RECOVERY_FAILED"

    next_retry_at = now_dt + timedelta(seconds=_recovery_backoff_seconds(attempt))
    _update_recovery_state(
        key,
        status=failure_status,
        in_flight=False,
        completed_at=now_dt,
        last_error=msg or failure_status,
        next_retry_at=next_retry_at,
        after_latest=after_latest,
        generation=int(snapshot_after.get("generation", 0) or 0),
    )
    _log(
        f"[SyncRecovery] event=FAILED symbol={key[0]} tf={key[1]} attempt={attempt} "
        f"before_latest={before_latest} after_latest={after_latest} error={msg or failure_status} "
        f"coverage={after_coverage} next_retry_at={next_retry_at}"
    )


def _request_candle_recovery(
    symbol: str,
    timeframe_key: str,
    *,
    days: int,
    reader: str,
) -> dict:
    key = _candle_key(symbol, timeframe_key)
    now_dt = datetime.now()
    phase = _market_phase(now_dt)
    before_latest = get_candle_snapshot(symbol, timeframe_key, source=f"{reader}:queue").get("latest_candle_ts")
    with _RECOVERY_STATE_LOCK:
        state = dict(_recovery_default_state())
        state.update(_RECOVERY_STATE.get(key, {}))

        if state.get("in_flight"):
            return dict(state)

        last_requested_at = state.get("last_requested_at")
        if (
            phase == "OPEN"
            and last_requested_at is not None
            and getattr(last_requested_at, "date", lambda: None)() != now_dt.date()
        ):
            state["next_retry_at"] = None
            state["attempt_count"] = 0

        next_retry_at = state.get("next_retry_at")
        if next_retry_at and now_dt < next_retry_at:
            return dict(state)

        attempt = int(state.get("attempt_count", 0) or 0) + 1
        state.update(
            status="RECOVERY_QUEUED",
            in_flight=True,
            attempt_count=attempt,
            started_at=now_dt,
            last_requested_at=now_dt,
            before_latest=before_latest,
        )
        _RECOVERY_STATE[key] = dict(state)

    try:
        future = _get_recovery_executor().submit(
            _run_candle_recovery_job,
            symbol,
            timeframe_key,
            days=days,
            attempt=attempt,
            reader=reader,
        )
        return _update_recovery_state(key, future=future)
    except Exception as exc:
        next_retry_at = now_dt + timedelta(seconds=_recovery_backoff_seconds(attempt))
        with _RECOVERY_STATE_LOCK:
            failed_state = dict(_recovery_default_state())
            failed_state.update(_RECOVERY_STATE.get(key, {}))
            failed_state.update(
                status="RECOVERY_FAILED",
                in_flight=False,
                completed_at=now_dt,
                last_error=f"{type(exc).__name__}: {exc}",
                next_retry_at=next_retry_at,
            )
            _RECOVERY_STATE[key] = dict(failed_state)
            return dict(failed_state)


def read_live_strategy_candles(
    symbol: str,
    timeframe_key: str = "5m",
    *,
    days: int = 10,
    reader: str = "strategy_engine",
) -> dict:
    key = _candle_key(symbol, timeframe_key)
    snapshot = get_candle_snapshot(symbol, timeframe_key, source=f"{reader}:initial")
    latest_ts = snapshot.get("latest_candle_ts")
    health = _classify_candle_health(latest_ts, timeframe_key)
    recovery_state = _get_recovery_state(key)
    should_sync = bool(
        health["market_phase"] == "OPEN"
        and (
            snapshot.get("dataframe") is None
            or snapshot["dataframe"].empty
            or health["input_status"] in {"STALE", "NO_DATA"}
        )
    )

    if should_sync:
        recovery_state = _request_candle_recovery(
            symbol,
            timeframe_key,
            days=days,
            reader=reader,
        )

    recovery_status = _public_recovery_status(recovery_state, health)
    snapshot = _publish_candle_snapshot(
        symbol,
        timeframe_key,
        snapshot.get("dataframe"),
        source=f"{reader}:steady",
        status=health["input_status"],
        recovery_status=recovery_status,
        recovery_attempt_count=int(recovery_state.get("attempt_count", 0) or 0),
        verify_latest=snapshot.get("latest_candle_ts"),
    )
    snapshot["block_alerts"] = bool(
        health["block_alerts"] or recovery_status in {"RECOVERY_QUEUED", "SYNCING", "FETCH_FAILED", "CACHE_PUBLICATION_FAILED", "RECOVERY_FAILED"}
    )
    snapshot["expected_latest_feed_ts"] = health["expected_latest_feed_ts"]
    snapshot["expected_latest_closed_ts"] = health["expected_latest_feed_ts"]
    snapshot["expected_session_final_ts"] = health.get("expected_session_final_ts")
    snapshot["lag_sec"] = health["lag_sec"]
    snapshot["lag_tolerance_sec"] = health["lag_tolerance_sec"]
    snapshot["stale_after_sec"] = health["stale_after_sec"]
    snapshot["broker_candle_grace_sec"] = BROKER_CANDLE_GRACE_SEC
    snapshot["degraded_lag_bars"] = DEGRADED_LAG_BARS
    snapshot["stale_lag_bars"] = STALE_LAG_BARS
    snapshot["market_phase"] = health["market_phase"]
    snapshot["recovery_in_flight"] = bool(recovery_state.get("in_flight"))
    snapshot["recovery_started_at"] = recovery_state.get("started_at")
    snapshot["last_recovery_completed_at"] = recovery_state.get("completed_at")
    snapshot["last_recovery_error"] = recovery_state.get("last_error")
    snapshot["next_retry_at"] = recovery_state.get("next_retry_at")
    snapshot["cache_generation"] = int(snapshot.get("candle_generation", snapshot.get("generation", 0)) or 0)
    snapshot["tick_generation"] = int(snapshot.get("tick_generation", 0) or 0)

    age_sec = _candle_age_seconds(latest_ts)
    last_read = _CANDLE_PIPELINE_LOG_STATE.get(("read", key), {})
    generation = int(snapshot.get("candle_generation", snapshot.get("generation", 0)) or 0)
    if generation != last_read.get("generation") or (time.time() - float(last_read.get("ts", 0) or 0)) > 60:
        _CANDLE_PIPELINE_LOG_STATE[("read", key)] = {"ts": time.time(), "generation": generation}
        _log(
            f"[StrategyRead] reader={reader} symbol={key[0]} tf={key[1]} rows={snapshot.get('rows', 0)} "
            f"latest={latest_ts} candle_generation={generation} tick_generation={snapshot.get('tick_generation', 0)} age_sec={age_sec} "
            f"status={snapshot.get('status')} recovery={snapshot.get('recovery_status')} "
            f"cache_id={snapshot.get('cache_id')}"
        )

    out = dict(snapshot)
    out["dataframe"] = snapshot["dataframe"].copy()
    out["age_sec"] = age_sec
    out["stale_limit_sec"] = snapshot.get("stale_after_sec", _timeframe_seconds(timeframe_key) + 90)
    return out


def get_candle_pipeline_diagnostics(symbol: str, timeframe_key: str = "5m") -> dict:
    snap = get_candle_snapshot(symbol, timeframe_key, source="diagnostics")
    latest_ts = snap.get("latest_candle_ts")
    health = _classify_candle_health(latest_ts, timeframe_key)
    recovery_state = _get_recovery_state(_candle_key(symbol, timeframe_key))
    return {
        "symbol": snap.get("symbol"),
        "timeframe": snap.get("timeframe"),
        "rows": snap.get("rows", 0),
        "latest_candle_ts": latest_ts,
        "age_sec": _candle_age_seconds(latest_ts),
        "generation": snap.get("candle_generation", snap.get("generation", 0)),
        "tick_generation": snap.get("tick_generation", 0),
        "status": snap.get("status", "UNKNOWN"),
        "recovery_status": snap.get("recovery_status", "UNKNOWN"),
        "recovery_attempt_count": int(recovery_state.get("attempt_count", snap.get("recovery_attempt_count", 0)) or 0),
        "expected_latest_feed_ts": health.get("expected_latest_feed_ts"),
        "expected_latest_closed_ts": health.get("expected_latest_feed_ts"),
        "expected_session_final_ts": health.get("expected_session_final_ts"),
        "lag_sec": health.get("lag_sec"),
        "block_alerts": health.get("block_alerts"),
        "broker_candle_grace_sec": BROKER_CANDLE_GRACE_SEC,
        "degraded_lag_bars": DEGRADED_LAG_BARS,
        "stale_lag_bars": STALE_LAG_BARS,
        "cache_id": snap.get("cache_id"),
        "legacy_cache_id": snap.get("legacy_cache_id"),
        "feed_mode": EXPECTED_FEED_CANDLE_MODE,
        "market_phase": health.get("market_phase"),
        "recovery_in_flight": bool(recovery_state.get("in_flight")),
        "recovery_started_at": recovery_state.get("started_at"),
        "last_recovery_completed_at": recovery_state.get("completed_at"),
        "last_recovery_error": recovery_state.get("last_error"),
        "next_retry_at": recovery_state.get("next_retry_at"),
        "cache_generation": snap.get("candle_generation", snap.get("generation", 0)),
    }


def _legacy_get_cached_df_removed(symbol: str, timeframe_key: str = "5m"):
    """
    Get the current DataFrame for symbol/TF.
    Automatically loads from DB if cache is empty.
    Never triggers an API call (use ensure_cache_loaded for that).
    """
    with _CANDLE_CACHE_LOCK:
        key = (symbol, timeframe_key)
        if key in _CANDLE_CACHE and not _CANDLE_CACHE[key].empty:
            return _CANDLE_CACHE[key].copy()

    # Not in cache — load from DB
    df = get_data_from_db(symbol, timeframe_key=timeframe_key)
    if df is not None and not df.empty:
        with _CANDLE_CACHE_LOCK:
            _CANDLE_CACHE[(symbol, timeframe_key)] = df
        return df
    return None


def _legacy_ensure_cache_loaded_removed_v3(symbol: str, timeframe_key: str = "5m", days: int = 10) -> bool:
    """
    Ensure the cache has recent data for symbol/TF.
    Fetches from API only if DB is empty or a new candle has closed.
    Returns True if cache was updated.

    v96 FIX (reverting v95 over-block): v95 unconditionally blocked ALL
    historical fetches during live market hours via _BLOCK_HISTORY_IN_LIVE.
    This broke the ONLY mechanism in the codebase that ever writes new OHLC
    candle bars into the DB — MarketCache._refresh() only updates scalar LTP
    values (spot_price/ce_ltp/pe_ltp) from WS ticks, it does NOT aggregate
    ticks into candles or persist them anywhere. Every strategy indicator
    (MACD/EMA/ADX/RSI/Bollinger/Ichimoku in strategies.py) computes off the
    candle DataFrame's close/high/low/volume columns via .ewm()/.rolling().
    With history fetch fully blocked, that DataFrame froze at session-start
    values, iloc[-1]/iloc[-2] never advanced, and NO crossover could ever be
    detected — explaining the "zero alerts AND zero rejections" symptom on a
    high-volatility expiry day.
    The throttle below (age > interval+15s) was ALREADY correct and
    sufficient on its own — it only refetches once a candle has genuinely
    closed (~every 5min15s for the 5m timeframe), not continuously. The
    actual root cause of excessive [History] log spam was a SEPARATE
    duplicate pipeline (the dashboard AutoRefresh loop calling
    fetch_and_save_historical_data directly, bypassing this throttle) — now
    fixed by routing that loop through THIS function instead (see dashboard.py).
    """
    key = (symbol, timeframe_key)
    df  = get_data_from_db(symbol, timeframe_key=timeframe_key)

    # Check if we need a fresh API fetch
    needs_fetch = df is None or df.empty
    if not needs_fetch and not df.empty:
        try:
            import pandas as _pd
            interval = {"1m": 60, "3m": 180, "5m": 300, "15m": 900}.get(timeframe_key, 300)
            age = (_pd.Timestamp.now() - _pd.Timestamp(df.index[-1])).total_seconds()
            needs_fetch = age > (interval + 15)
        except Exception:
            pass

    if needs_fetch:
        # v96 FIX: Removed the v95 unconditional live-market block here.
        # This throttle (needs_fetch only True when a candle has genuinely
        # closed) is the correct, sufficient gate on its own — it does NOT
        # cause excessive API calls. Blocking it entirely starved every
        # strategy indicator of fresh candles (see docstring above).
        fetch_and_save_historical_data(symbol, timeframe_key=timeframe_key, days=days)
        df = get_data_from_db(symbol, timeframe_key=timeframe_key)

    if df is not None and not df.empty:
        with _CANDLE_CACHE_LOCK:
            _CANDLE_CACHE[key] = df
            _CACHE_LOADED[key] = datetime.now()
        return True
    return False


def _legacy_update_cache_tick_removed_v3(symbol: str, ltp: float):
    """
    Update the in-progress (latest) candle in the cache with a live tick.
    Called by WebSocket _on_data for every price update.
    This is the ONLY update needed between candle closes.
    """
    ltp = float(ltp)
    if ltp <= 0:
        return
    with _CANDLE_CACHE_LOCK:
        for tf in ["1m", "3m", "5m", "15m", "30m"]:
            key = (symbol, tf)
            if key not in _CANDLE_CACHE:
                continue
            df = _CANDLE_CACHE[key]
            if df.empty:
                continue
            try:
                last = df.index[-1]
                df.at[last, "close"] = ltp
                if ltp > df.at[last, "high"]:
                    df.at[last, "high"] = ltp
                if ltp < df.at[last, "low"]:
                    df.at[last, "low"] = ltp
                _CANDLE_CACHE[key] = df
            except Exception:
                pass


def get_cache_summary() -> dict:
    """Return a summary of what's in the cache (for diagnostics)."""
    with _CANDLE_CACHE_LOCK:
        return {
            str(k): f"{len(v)} candles, last: {str(v.index[-1])[:16]}"
            for k, v in _CANDLE_CACHE.items() if not v.empty
        }


def get_cached_df(symbol: str, timeframe_key: str = "5m"):
    """Compatibility wrapper that now returns the authoritative published snapshot."""
    snapshot = get_candle_snapshot(symbol, timeframe_key, source="legacy_cache_read")
    df = snapshot.get("dataframe")
    if df is not None and not df.empty:
        return df
    return None


def _legacy_ensure_cache_loaded_removed(symbol: str, timeframe_key: str = "5m", days: int = 10) -> bool:
    """Refresh/publish candle data when the latest closed candle is stale."""
    key = _candle_key(symbol, timeframe_key)
    df = get_data_from_db(symbol, timeframe_key=timeframe_key)

    needs_fetch = df is None or df.empty
    if not needs_fetch and not df.empty:
        try:
            interval = {"1m": 60, "3m": 180, "5m": 300, "15m": 900}.get(timeframe_key, 300)
            age = _candle_age_seconds(df.index[-1])
            needs_fetch = age is None or age > (interval + 15)
        except Exception as exc:
            needs_fetch = True
            _log(f"[HistoryGate] symbol={key[0]} tf={key[1]} age_check_failed={exc}")

    if needs_fetch:
        fetch_and_save_historical_data(symbol, timeframe_key=timeframe_key, days=days)
        df = get_data_from_db(symbol, timeframe_key=timeframe_key)

    if df is not None and not df.empty:
        _publish_candle_snapshot(symbol, timeframe_key, df, source="ensure_cache_loaded")
        return True
    return False


def _legacy_update_cache_tick_removed(symbol: str, ltp: float):
    """
    Update the latest in-progress candle in the shared snapshot with a live tick.
    This preserves existing WS behavior while keeping the authoritative reader in sync.
    """
    ltp = float(ltp)
    if ltp <= 0:
        return
    with _CANDLE_CACHE_LOCK:
        for tf in ["1m", "3m", "5m", "15m", "30m"]:
            key = _candle_key(symbol, tf)
            if key not in _CANDLE_CACHE:
                continue
            df = _CANDLE_CACHE[key].copy()
            if df.empty:
                continue
            try:
                last = df.index[-1]
                df.at[last, "close"] = ltp
                if ltp > df.at[last, "high"]:
                    df.at[last, "high"] = ltp
                if ltp < df.at[last, "low"]:
                    df.at[last, "low"] = ltp
                _publish_candle_snapshot(symbol, tf, df, source="ws_tick")
            except Exception as exc:
                _log(f"[TickCache] symbol={symbol} tf={tf} error={exc}")


def _legacy_ensure_cache_loaded_removed_v2(symbol: str, timeframe_key: str = "5m", days: int = 10) -> bool:
    """Refresh/publish candle data only when the latest closed candle is genuinely stale."""
    key = _candle_key(symbol, timeframe_key)
    df = get_data_from_db(symbol, timeframe_key=timeframe_key)

    needs_fetch = df is None or df.empty
    if not needs_fetch and not df.empty:
        try:
            health = _classify_candle_health(df.index[-1], timeframe_key)
            needs_fetch = health["input_status"] == "STALE"
        except Exception as exc:
            needs_fetch = True
            _log(f"[HistoryGate] symbol={key[0]} tf={key[1]} age_check_failed={exc}")

    if needs_fetch:
        fetch_and_save_historical_data(symbol, timeframe_key=timeframe_key, days=days)
        df = get_data_from_db(symbol, timeframe_key=timeframe_key)

    if df is not None and not df.empty:
        _publish_candle_snapshot(symbol, timeframe_key, df, source="ensure_cache_loaded")
        return True
    return False


def _legacy_update_cache_tick_removed_v2(symbol: str, ltp: float):
    """
    Update the latest in-progress candle in the shared snapshot with a live tick.
    This preserves existing WS behavior while keeping the authoritative reader in sync.
    """
    ltp = float(ltp)
    if ltp <= 0:
        return
    with _CANDLE_CACHE_LOCK:
        for tf in ["1m", "3m", "5m", "15m", "30m"]:
            key = _candle_key(symbol, tf)
            if key not in _CANDLE_CACHE:
                continue
            df = _CANDLE_CACHE[key].copy()
            if df.empty:
                continue
            try:
                last = df.index[-1]
                df.at[last, "close"] = ltp
                if ltp > df.at[last, "high"]:
                    df.at[last, "high"] = ltp
                if ltp < df.at[last, "low"]:
                    df.at[last, "low"] = ltp
                _publish_candle_snapshot(symbol, tf, df, source="ws_tick")
            except Exception as exc:
                _log(f"[TickCache] symbol={symbol} tf={tf} error={exc}")


def ensure_cache_loaded(symbol: str, timeframe_key: str = "5m", days: int = 10) -> bool:
    """Refresh/publish candle data only when the latest closed candle is genuinely stale."""
    key = _candle_key(symbol, timeframe_key)
    df = get_data_from_db(symbol, timeframe_key=timeframe_key)

    needs_fetch = df is None or df.empty
    if not needs_fetch and not df.empty:
        try:
            health = _classify_candle_health(df.index[-1], timeframe_key)
            needs_fetch = health["input_status"] == "STALE"
        except Exception as exc:
            needs_fetch = True
            _log(f"[HistoryGate] symbol={key[0]} tf={key[1]} age_check_failed={exc}")

    if needs_fetch:
        fetch_and_save_historical_data(symbol, timeframe_key=timeframe_key, days=days)
        df = get_data_from_db(symbol, timeframe_key=timeframe_key)

    if df is not None and not df.empty:
        _publish_candle_snapshot(symbol, timeframe_key, df, source="ensure_cache_loaded")
        return True
    return False


def _resolve_live_tick_bucket(timeframe_key: str):
    """Return the current market bucket start for live WS candle updates."""
    bucket_ts = _expected_latest_feed_candle_ts(
        timeframe_key,
        now_ts=datetime.now(),
        feed_mode=EXPECTED_FEED_CANDLE_MODE,
    )
    return _normalize_market_timestamp(bucket_ts)


def update_cache_tick(symbol: str, ltp: float):
    """
    Update the latest in-progress candle in the shared snapshot with a live tick.
    This preserves existing WS behavior while keeping the authoritative reader in sync.
    """
    ltp = float(ltp)
    if ltp <= 0:
        return
    tick_ts = _normalize_market_timestamp(datetime.now())
    with _CANDLE_CACHE_LOCK:
        for tf in ["1m", "3m", "5m", "15m", "30m"]:
            key = _candle_key(symbol, tf)
            if key not in _CANDLE_CACHE:
                continue
            df = _CANDLE_CACHE[key].copy()
            if df.empty:
                continue
            try:
                last = _normalize_market_timestamp(df.index[-1])
                current_bucket = _resolve_live_tick_bucket(tf)
                if current_bucket is not None and last is not None and current_bucket > last:
                    # WS ticks must advance the in-progress candle immediately at the bucket boundary;
                    # otherwise the strategy engine stays one closed bar behind until a later history fetch.
                    df.loc[current_bucket, ["open", "high", "low", "close", "volume"]] = [ltp, ltp, ltp, ltp, 0]
                    last = current_bucket
                elif current_bucket is not None and last is not None and current_bucket < last:
                    last = df.index[-1]
                df.at[last, "close"] = ltp
                if ltp > df.at[last, "high"]:
                    df.at[last, "high"] = ltp
                if ltp < df.at[last, "low"]:
                    df.at[last, "low"] = ltp
                _CACHE_LOADED[key] = tick_ts or datetime.now()
                _publish_candle_snapshot(symbol, tf, df, source="ws_tick")
            except Exception as exc:
                _log(f"[TickCache] symbol={symbol} tf={tf} error={exc}")


def desktop_prepare_shutdown() -> None:
    """Best-effort shutdown hook used by the desktop launcher."""
    try:
        request_shutdown()
    except Exception:
        pass
    try:
        LIVE_FEED.stop()
    except Exception as exc:
        _ERROR_LOGGER.error("LIVE_FEED stop failed: %s", exc)
    try:
        _SESSION.invalidate()
    except Exception:
        pass
