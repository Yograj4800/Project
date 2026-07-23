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
import sqlite3
from datetime import datetime, timedelta, date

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
    _CONNECTION_STATUS["client_id"] = CLIENT_ID or "(not set)"
    _CONNECTION_STATUS["api_key"] = (API_KEY[:4] + "****") if len(API_KEY) > 4 else "(not set)"
    _CONNECTION_STATUS["credential_mode"] = _CREDENTIAL_SOURCE
    return runtime_creds

# ── Connection status (visible to UI) ─────────────────────────────────────────
_CONNECTION_STATUS = {
    "state":        "disconnected",   # disconnected | connecting | connected | failed
    "message":      "Not connected",
    "last_attempt": None,
    "login_time":   None,
    "client_id":    CLIENT_ID or "(not set)",
    "api_key":      (API_KEY[:4] + "****") if len(API_KEY) > 4 else "(not set)",
    "error":        None,
    "packages_ok":  False,
    "credential_mode": _CREDENTIAL_SOURCE,
}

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


def get_broker_credentials_status() -> dict:
    refresh_runtime_credentials()
    return {
        "configured": bool(API_KEY and CLIENT_ID and PIN and TOTP_SECRET),
        "source": _CONNECTION_STATUS.get("credential_mode", _CREDENTIAL_SOURCE),
        "client_id": CLIENT_ID,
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
    _SESSION.invalidate()


def clear_broker_credentials() -> None:
    clear_secure_broker_credentials()
    refresh_runtime_credentials()
    _SESSION.invalidate()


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

    def record_failure(self, error_str: str = ""):
        with self._lock:
            if self._is_net_err(error_str):
                if not self._offline:
                    self._offline       = True
                    self._offline_until = time.time() + self.NETWORK_RETRY_S
                    msg = "NETWORK OFFLINE — DNS/internet unavailable"
                    print(f"[Network] {msg}")
                    _CONNECTION_STATUS["state"]   = "offline"
                    _CONNECTION_STATUS["message"] = msg
                return  # never count network loss as rate-limit failure
            self._failures += 1
            if self._failures >= self.FAILURE_THRESHOLD:
                self._open_until = time.time() + self.RECOVERY_SECONDS
                _RATE_LIMITER.set_rate(0.4)
                msg = f"Circuit breaker OPEN — pausing API for {self.RECOVERY_SECONDS}s"
                print(f"[CircuitBreaker] {msg}")
                _CONNECTION_STATUS["state"]   = "failed"
                _CONNECTION_STATUS["message"] = msg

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
            return False

    @property
    def is_network_offline(self) -> bool:
        with self._lock:
            return self._offline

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
    LOGIN_COOLDOWN = 5   # seconds between login attempts (was 60 — too long for dashboard)

    def __init__(self):
        self._lock        = threading.Lock()
        self._api         = None
        self._login_time  = None
        self._last_attempt = 0.0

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

    def get(self):
        if not SMARTAPI_AVAILABLE:
            return None

        # Fast path: valid session exists
        if self._api is not None and self._login_time is not None:
            if (datetime.now() - self._login_time).total_seconds() < self.SESSION_TTL:
                return self._api

        # Serialised login (only one thread at a time)
        if not self._lock.acquire(blocking=False):
            time.sleep(1.5)
            return self._api

        try:
            # Re-check under lock
            if self._api is not None and self._login_time is not None:
                if (datetime.now() - self._login_time).total_seconds() < self.SESSION_TTL:
                    return self._api

            if not self._credentials_ok():
                return None

            # Enforce cool-down between login attempts
            since_last = time.time() - self._last_attempt
            if since_last < self.LOGIN_COOLDOWN:
                wait = self.LOGIN_COOLDOWN - since_last
                _log(f"[Login] Cool-down: waiting {wait:.0f}s before next attempt")
                time.sleep(wait)

            self._last_attempt = time.time()
            _CONNECTION_STATUS["state"]        = "connecting"
            _CONNECTION_STATUS["message"]      = "Attempting login..."
            _CONNECTION_STATUS["last_attempt"] = datetime.now().strftime("%H:%M:%S")
            return self._do_login()
        finally:
            self._lock.release()

    # ── Core login — FIXED: calls generateToken(refreshToken) ─────────────────
    def _do_login(self):
        try:
            _log(f"[Login] Connecting as {CLIENT_ID} with API key {API_KEY[:4]}****")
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
            _log(f"[Login] TOTP generated: {totp}")

            data = api.generateSession(CLIENT_ID, PIN, totp)
            _log(f"[Login] generateSession response status: {data.get('status')} | msg: {data.get('message','')}")

            if data.get("status") is False or not data.get("data"):
                err = data.get("message", "Unknown error from generateSession")
                _log(f"[Login] FAILED — {err}")
                _CONNECTION_STATUS["state"]   = "failed"
                _CONNECTION_STATUS["message"] = f"Login failed: {err}"
                _CONNECTION_STATUS["error"]   = err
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
                self._feed_token = api.getfeedToken() or ""
                _log(f"[Login] Feed token obtained for WebSocket ({'OK' if self._feed_token else 'empty'})")
            except Exception as fe:
                self._auth_token = ""
                self._feed_token = ""
                _log(f"[Login] Feed token unavailable: {fe}")

            self._api        = api
            self._login_time = datetime.now()
            _CIRCUIT.record_success()

            jwt_prefix = str(data["data"].get("jwtToken", ""))[:12] + "..."
            _log(f"[Login] SUCCESS — JWT: {jwt_prefix}")
            _CONNECTION_STATUS["state"]      = "connected"
            _CONNECTION_STATUS["message"]    = f"Connected as {CLIENT_ID}"
            _CONNECTION_STATUS["login_time"] = self._login_time.strftime("%H:%M:%S")
            _CONNECTION_STATUS["error"]      = None
            return self._api

        except Exception as e:
            _log(f"[Login] Exception: {e}")
            _CIRCUIT.record_failure(str(e))
            _CONNECTION_STATUS["state"]   = "failed"
            _CONNECTION_STATUS["message"] = f"Login exception: {e}"
            _CONNECTION_STATUS["error"]   = str(e)
            return None

    def invalidate(self):
        with self._lock:
            self._api        = None
            self._login_time = None
        _CONNECTION_STATUS["state"]   = "disconnected"
        _CONNECTION_STATUS["message"] = "Session invalidated"

_SESSION = _SessionManager()

def get_smart_api_session():
    return _SESSION.get()

# ══════════════════════════════════════════════════════════════════════════════
# SAFE API CALL WRAPPER
# ══════════════════════════════════════════════════════════════════════════════
def _is_rate_limit(text: str) -> bool:
    t = (text or "").lower()
    return "exceeding access rate" in t or "access denied" in t or "rate" in t or "429" in t

def _safe_call(fn, *args, max_retries: int = 4, context: str = "", **kwargs):
    if _CIRCUIT.is_open():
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
                    _CIRCUIT.record_failure()
                    _RATE_LIMITER.set_rate(0.4)
                    _log(f"[RateLimit] {context}: {msg}")
                    continue
                if result.get("status") is False:
                    last_err = result.get("message", "status=False")
                    _log(f"[APIError] {context}: {last_err}")
                    return None, last_err

            _CIRCUIT.record_success()
            return result, None

        except Exception as e:
            last_err = str(e)
            if _is_rate_limit(last_err):
                _CIRCUIT.record_failure(last_err)
                _RATE_LIMITER.set_rate(0.35)
                continue
            _log(f"[Exception] {context}: {last_err}")
            return None, last_err

    _CIRCUIT.record_failure(last_err)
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
        result, err = _safe_call(api.getCandleData, params, context=ctx)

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
        df = _chunked_candle_fetch(api, info, timeframe_key, days)

    if df is None or df.empty:
        return False, f"No data returned for {symbol_name} [{timeframe_key}]."

    df = df.reset_index()
    df["symbol"] = symbol_name.upper()

    conn       = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
    table_name = f"history_{info['token']}_{timeframe_key}"
    df.to_sql(table_name, conn, if_exists="replace", index=False)
    conn.close()
    return True, f"Saved {len(df)} rows for {symbol_name} [{timeframe_key}]."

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


def load_trade_history(days: int = 5) -> list:
    """Load closed trades from the last N days for the Alert Log."""
    try:
        _ensure_trade_history_table()
        cutoff = (datetime.now() - __import__("datetime").timedelta(days=days)).strftime("%Y-%m-%d")
        conn   = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
        rows   = conn.execute("""
            SELECT uuid, contract, strategy, signal, entry_price, exit_price,
                   stop_loss, target, profit_pct, profit_inr, exit_reason,
                   entry_time, exit_time, trade_date, bull_score, confidence, conf_tier
            FROM trade_history
            WHERE trade_date >= ?
            ORDER BY id DESC
            LIMIT 200
        """, (cutoff,)).fetchall()
        conn.close()
        result = []
        for r in rows:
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
                "Profit (₹)":  f"₹{r[9]:+,.0f}" if r[9] is not None else "—",
                "Profit %":    f"{r[8]:+.2f}%" if r[8] is not None else "—",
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
        self._ws              = None
        self._ws_available:bool = False

        # Check if SmartWebSocketV2 is importable
        try:
            from SmartApi.smartWebSocketV2 import SmartWebSocketV2 as _WSV2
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
        if self._active:
            self._subscribe_more(symbol_names)
            return True

        token_list = self._build_token_list(symbol_names)
        if not token_list:
            return False

        self._thread = threading.Thread(
            target=self._run_ws, args=(token_list,), daemon=True, name="AngelWS"
        )
        self._active = True
        self._thread.start()
        _log(f"[WebSocket] Started for {len(symbol_names)} symbols")
        return True

    def stop(self):
        self._active = False
        if self._ws:
            try:
                self._ws.close_connection()
            except Exception:
                pass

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

                    # Update candle cache with live tick — no API call needed
                    try:
                        update_cache_tick(sym, price)
                    except Exception:
                        pass
        except Exception:
            pass

    def _on_error(self, wsapp, error):
        _log(f"[WebSocket] Error: {error}")

    def _on_close(self, wsapp):
        _log("[WebSocket] Connection closed")
        self._active = False

    def _on_open(self, wsapp):
        """Called by SmartWebSocketV2 AFTER the connection is established.
        Subscribe tokens HERE — not before connect() — because the internal
        wsapp.send() called inside subscribe() is None until the socket opens.
        'NoneType has no attribute send' is caused by subscribing before open.
        """
        _log("[WebSocket] Connection opened — subscribing tokens")
        tokens = getattr(self, "_pending_tokens", [])
        if tokens:
            try:
                self._ws.subscribe("live_feed", 1, tokens)
                _log(f"[WebSocket] Subscribed {sum(len(g['tokens']) for g in tokens)} tokens")
            except Exception as e:
                _log(f"[WebSocket] subscribe in on_open failed: {e}")

    def _run_ws(self, token_list: list):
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
                    _log(f"[WebSocket] Exception in thread: {e}")
            except Exception as e:
                _log(f"[WebSocket] Exception in thread: {e}")
            finally:
                retry_count += 1
                if self._active:
                    _time.sleep(min(5 * retry_count, 30))

        _log("[WebSocket] Thread exiting")
        self._active = False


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
      f"CLIENT_ID={CLIENT_ID or '(NOT SET)'}, API_KEY={API_KEY[:4]+'****' if API_KEY else '(NOT SET)'}")


def force_reconnect():
    """Wipe the cached session so the next API call triggers a fresh login."""
    _SESSION.invalidate()
    _CIRCUIT.record_success()   # reset circuit breaker too
    _log("[api_helper] Session forcibly cleared — next call will re-login.")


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
_CANDLE_CACHE_LOCK = threading.Lock()
_CACHE_LOADED: dict = {}          # (symbol, tf) → datetime of last DB/API load


def get_cached_df(symbol: str, timeframe_key: str = "5m"):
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


def ensure_cache_loaded(symbol: str, timeframe_key: str = "5m", days: int = 10) -> bool:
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


def update_cache_tick(symbol: str, ltp: float):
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
