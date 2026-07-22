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
from enum import Enum
from typing import Any, Optional

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


class HistoryLifecycleContext(str, Enum):
    STARTUP = "STARTUP"
    LATE_START = "LATE_START"
    NEW_CONTRACT = "NEW_CONTRACT"
    NORMAL_LIVE = "NORMAL_LIVE"
    MANUAL_RECOVERY = "MANUAL_RECOVERY"
    CACHE_RECOVERY = "CACHE_RECOVERY"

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
import collections
import sqlite3
import shutil
from datetime import datetime, timedelta, date, timezone

import pandas as pd
import requests
from dotenv import load_dotenv

# ── Credentials ───────────────────────────────────────────────────────────────
_env_candidates = [
    os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"),
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"),
    os.path.join(os.getcwd(), ".env"),
]
_env_seen = set()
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


API_KEY     = _clean_env(os.getenv("API_KEY",     ""))
CLIENT_ID   = _clean_env(os.getenv("CLIENT_ID",   ""))
PIN         = _clean_env(os.getenv("PIN",         ""))
TOTP_SECRET = _clean_env(os.getenv("TOTP_SECRET", ""))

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
    "generation":   0,
    "login_count":  0,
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


# ── File paths ─────────────────────────────────────────────────────────────────
BASE_DIR           = os.path.dirname(os.path.abspath(__file__))
TOKEN_MAP_FILE     = os.path.join(BASE_DIR, "nse_tokens.json")
NFO_TOKEN_MAP_FILE = os.path.join(BASE_DIR, "nfo_tokens.json")
IST                = timezone(timedelta(hours=5, minutes=30))
_preferred_runtime_root = os.path.join(
    os.environ.get("LOCALAPPDATA", BASE_DIR),
    "NSE_AI_Trading_Terminal",
)
_fallback_runtime_root = os.path.join(BASE_DIR, "runtime")
RUNTIME_ROOT = _preferred_runtime_root
try:
    for _runtime_dir in (
        RUNTIME_ROOT,
        os.path.join(RUNTIME_ROOT, "logs"),
        os.path.join(RUNTIME_ROOT, "data"),
        os.path.join(RUNTIME_ROOT, "state"),
    ):
        os.makedirs(_runtime_dir, exist_ok=True)
except Exception:
    RUNTIME_ROOT = _fallback_runtime_root
    for _runtime_dir in (
        RUNTIME_ROOT,
        os.path.join(RUNTIME_ROOT, "logs"),
        os.path.join(RUNTIME_ROOT, "data"),
        os.path.join(RUNTIME_ROOT, "state"),
    ):
        os.makedirs(_runtime_dir, exist_ok=True)
RUNTIME_LOG_DIR    = os.path.join(RUNTIME_ROOT, "logs")
RUNTIME_DATA_DIR   = os.path.join(RUNTIME_ROOT, "data")
RUNTIME_STATE_DIR  = os.path.join(RUNTIME_ROOT, "state")

# Keep runtime state out of OneDrive-synced source folders. If an existing
# project-local database is present, migrate it once so the legacy session
# state survives the reliability upgrade.
_LEGACY_DATA_DIR = os.path.join(BASE_DIR, "data")
_LEGACY_DB_FILE = os.path.join(_LEGACY_DATA_DIR, "trading_data.db")
DB_FILE = os.path.join(RUNTIME_DATA_DIR, "trading_data.db")
if not os.path.exists(DB_FILE) and os.path.exists(_LEGACY_DB_FILE):
    try:
        shutil.copy2(_LEGACY_DB_FILE, DB_FILE)
    except Exception:
        pass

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
_GLOBAL_AUTHORITY_MODE: bool = True
_GLOBAL_PORTFOLIO_AUTHORITY: str = "OFF"
_TRADING_MODE_DEFAULT: str = "PAPER"
_LEGACY_ADMISSION_DEFAULT: bool = True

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
                print("[Network] ONLINE — connectivity restored")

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
                print("[CircuitBreaker] CLOSED — resuming.")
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
_REPEATED_LOG_GUARD = {}

_BROKER_HEALTH = {
    "AUTH": "DISCONNECTED",
    "REST": "IDLE",
    "HISTORY": "IDLE",
    "WEBSOCKET": "DISCONNECTED",
    "TICKS": "STALE",
}

_HEARTBEATS = {
    "broker_auth": {"state": "idle", "last_start": None, "last_success": None, "last_duration": 0.0, "stale_threshold": 120.0, "last_error": "", "restart_count": 0},
    "history_scheduler": {"state": "idle", "last_start": None, "last_success": None, "last_duration": 0.0, "stale_threshold": 60.0, "last_error": "", "restart_count": 0},
    "websocket": {"state": "idle", "last_start": None, "last_success": None, "last_duration": 0.0, "stale_threshold": 15.0, "last_error": "", "restart_count": 0},
    "ticks": {"state": "idle", "last_start": None, "last_success": None, "last_duration": 0.0, "stale_threshold": 15.0, "last_error": "", "restart_count": 0},
}

_LIVE_HISTORY_ALLOWED_REASONS = {
    "STARTUP_MINIMUM_WARMUP",
    "LATE_START_INITIALIZATION",
    "NEW_CONTRACT_MINIMUM_WARMUP",
    "CONFIRMED_CANDLE_GAP_RECOVERY",
    "VERIFIED_CACHE_DATA_LOSS",
    "MANUAL_USER_RECOVERY",
}

_HISTORY_STATE = {
    "mode": "MINIMAL_REQUIRED_ONLY",
    "session_history_request_count": 0,
    "history_requests_by_reason": {},
    "history_requests_by_symbol": {},
    "blocked_requests_by_reason": {},
    "queued_request_count": 0,
    "in_flight_request_count": 0,
    "completed_count": 0,
    "timeout_count": 0,
    "timed_out_request_count": 0,
    "rejected_duplicate_count": 0,
    "duplicate_requests_blocked": 0,
    "circuit_state": "CLOSED",
    "last_completed_request": None,
    "next_allowed_request_time": None,
    "last_request_by_key": {},
    "in_flight_keys": set(),
    "last_history_request_time": None,
    "last_history_request_reason": None,
    "cooldown_per_symbol_sec": 300,
    "global_cooldown_sec": 15,
    "request_timeout_sec": 15,
    "max_in_flight": 1,
}
_HISTORY_LOCK = threading.Lock()
_HISTORY_DECISION_LOG_STATE: dict[str, str] = {}

def _log(msg: str):
    ts = datetime.now().strftime("%H:%M:%S")
    entry = f"{ts} | {msg}"
    if entry == _REPEATED_LOG_GUARD.get("last_entry"):
        _REPEATED_LOG_GUARD["repeat_count"] = _REPEATED_LOG_GUARD.get("repeat_count", 0) + 1
        if _REPEATED_LOG_GUARD["repeat_count"] > 3:
            return
    else:
        _REPEATED_LOG_GUARD["last_entry"] = entry
        _REPEATED_LOG_GUARD["repeat_count"] = 0
    _RETRY_LOG.appendleft(entry)
    print(entry)
    try:
        day_dir = os.path.join(RUNTIME_LOG_DIR, date.today().strftime("%Y-%m-%d"))
        os.makedirs(day_dir, exist_ok=True)
        with open(os.path.join(day_dir, "app.log"), "a", encoding="utf-8") as _lf:
            _lf.write(entry + "\n")
    except Exception:
        pass

def get_retry_logs(limit: int = 100):
    return list(_RETRY_LOG)[:limit]

def _mark_health(domain: str, state: str, *, detail: str = ""):
    _BROKER_HEALTH[domain] = state
    if detail:
        _CONNECTION_STATUS[f"{domain.lower()}_detail"] = detail[:160]

def _heartbeat_start(name: str):
    hb = _HEARTBEATS.get(name)
    if hb is None:
        return time.time()
    hb["state"] = "running"
    hb["last_start"] = datetime.now(IST).isoformat()
    return time.time()

def _heartbeat_end(name: str, started_at: float, *, ok: bool, error: str = ""):
    hb = _HEARTBEATS.get(name)
    if hb is None:
        return
    hb["last_duration"] = round(max(0.0, time.time() - started_at), 3)
    hb["state"] = "healthy" if ok else "error"
    if ok:
        hb["last_success"] = datetime.now(IST).isoformat()
        hb["last_error"] = ""
    else:
        hb["last_error"] = str(error)[:200]

def get_runtime_diagnostics() -> dict:
    return {
        "connection": dict(_CONNECTION_STATUS),
        "health": dict(_BROKER_HEALTH),
        "heartbeats": {k: dict(v) for k, v in _HEARTBEATS.items()},
        "history": dict(_HISTORY_STATE),
    }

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
        self._lock         = threading.Lock()
        self._api          = None
        self._login_time   = None
        self._last_attempt = 0.0
        self._auth_token   = ""
        self._feed_token   = ""
        self._refresh_token = ""
        self._generation   = 0
        self._login_count  = 0

    def _credentials_ok(self) -> bool:
        ok = bool(API_KEY and CLIENT_ID and PIN and TOTP_SECRET)
        if not ok:
            missing = [n for n, v in [("API_KEY", API_KEY), ("CLIENT_ID", CLIENT_ID),
                                       ("PIN", PIN), ("TOTP_SECRET", TOTP_SECRET)] if not v]
            _CONNECTION_STATUS["state"]   = "failed"
            _CONNECTION_STATUS["message"] = f"Credentials missing in .env: {', '.join(missing)}"
            _CONNECTION_STATUS["error"]   = "Edit .env and set all four values"
        return ok

    def get(self):
        if not SMARTAPI_AVAILABLE:
            return None

        # Fast path: valid session exists
        if self._api is not None and self._login_time is not None:
            if (datetime.now() - self._login_time).total_seconds() < self.SESSION_TTL:
                _mark_health("AUTH", "HEALTHY")
                _CONNECTION_STATUS["generation"] = self._generation
                _CONNECTION_STATUS["login_count"] = self._login_count
                _log(f"[BrokerSession] REUSE generation={self._generation}")
                return self._api

        # Serialised login (only one thread at a time)
        if not self._lock.acquire(blocking=False):
            time.sleep(1.5)
            return self._api

        try:
            # Re-check under lock
            if self._api is not None and self._login_time is not None:
                if (datetime.now() - self._login_time).total_seconds() < self.SESSION_TTL:
                    _mark_health("AUTH", "HEALTHY")
                    _CONNECTION_STATUS["generation"] = self._generation
                    _CONNECTION_STATUS["login_count"] = self._login_count
                    _log(f"[BrokerSession] REUSE generation={self._generation}")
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
            started_at = _heartbeat_start("broker_auth")
            _CONNECTION_STATUS["state"]        = "connecting"
            _CONNECTION_STATUS["message"]      = "Attempting login..."
            _CONNECTION_STATUS["last_attempt"] = datetime.now().strftime("%H:%M:%S")
            _mark_health("AUTH", "CONNECTING")
            return self._do_login(started_at=started_at)
        finally:
            self._lock.release()

    # ── Core login — FIXED: calls generateToken(refreshToken) ─────────────────
    def _do_login(self, started_at: float | None = None):
        try:
            _log("[BrokerSession] LOGIN_START")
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
                self._refresh_token = refresh_token
                _log(f"[Login] Feed token obtained for WebSocket ({'OK' if self._feed_token else 'empty'})")
            except Exception as fe:
                self._auth_token = ""
                self._feed_token = ""
                self._refresh_token = refresh_token
                _log(f"[Login] Feed token unavailable: {fe}")

            self._api        = api
            self._login_time = datetime.now()
            self._generation += 1
            self._login_count += 1
            _CIRCUIT.record_success()
            _mark_health("AUTH", "HEALTHY")
            _CONNECTION_STATUS["generation"] = self._generation
            _CONNECTION_STATUS["login_count"] = self._login_count
            _heartbeat_end("broker_auth", started_at or time.time(), ok=True)

            jwt_prefix = str(data["data"].get("jwtToken", ""))[:12] + "..."
            _log(f"[Login] SUCCESS — JWT: {jwt_prefix}")
            _log(f"[BrokerSession] LOGIN_SUCCESS generation={self._generation} login_count={self._login_count}")
            _CONNECTION_STATUS["state"]      = "connected"
            _CONNECTION_STATUS["message"]    = f"Connected as {CLIENT_ID}"
            _CONNECTION_STATUS["login_time"] = self._login_time.strftime("%H:%M:%S")
            _CONNECTION_STATUS["error"]      = None
            return self._api

        except Exception as e:
            _log(f"[Login] Exception: {e}")
            _CIRCUIT.record_failure(str(e))
            _mark_health("AUTH", "FAILED", detail=str(e))
            _heartbeat_end("broker_auth", started_at or time.time(), ok=False, error=str(e))
            _CONNECTION_STATUS["state"]   = "failed"
            _CONNECTION_STATUS["message"] = f"Login exception: {e}"
            _CONNECTION_STATUS["error"]   = str(e)
            return None

    def invalidate(self, reason: str = "manual_reset"):
        with self._lock:
            self._api        = None
            self._login_time = None
            self._auth_token = ""
            self._feed_token = ""
            self._refresh_token = ""
        _CONNECTION_STATUS["state"]   = "disconnected"
        _CONNECTION_STATUS["message"] = f"Session invalidated ({reason})"
        _mark_health("AUTH", "DISCONNECTED", detail=reason)

    def get_diagnostics(self) -> dict:
        return {
            "generation": self._generation,
            "login_count": self._login_count,
            "login_time": self._login_time.strftime("%H:%M:%S") if self._login_time else None,
            "has_auth_token": bool(self._auth_token),
            "has_feed_token": bool(self._feed_token),
        }

    def has_valid_session(self) -> bool:
        return (
            self._api is not None
            and self._login_time is not None
            and (datetime.now() - self._login_time).total_seconds() < self.SESSION_TTL
        )

_SESSION = _SessionManager()

def get_smart_api_session():
    return _SESSION.get()

def get_broker_session_diagnostics() -> dict:
    diag = _SESSION.get_diagnostics()
    diag["health"] = dict(_BROKER_HEALTH)
    return diag

def test_existing_broker_connection() -> dict:
    """
    Reuse the current authoritative session for health diagnostics.
    Never creates a second SmartConnect / generateSession path.
    """
    steps = []
    api = _SESSION.get()
    diag = get_broker_session_diagnostics()
    if not api:
        return {
            "ok": False,
            "steps": ["❌ No active broker session available"],
            "diagnostics": diag,
        }
    steps.append(f"✅ Reusing session generation={diag.get('generation', 0)} login_count={diag.get('login_count', 0)}")
    try:
        started_at = _heartbeat_start("broker_auth")
        ltp_resp = api.ltpData("NSE", "Nifty 50", "99926000")
        ok = bool(ltp_resp and ltp_resp.get("status"))
        if ok:
            _mark_health("REST", "HEALTHY")
            _heartbeat_end("broker_auth", started_at, ok=True)
            steps.append("✅ Existing session passed ltpData check for NIFTY 50")
            return {"ok": True, "steps": steps, "diagnostics": get_broker_session_diagnostics()}
        msg = str((ltp_resp or {}).get("message", "ltpData failed"))
        _mark_health("REST", "ERROR", detail=msg)
        _heartbeat_end("broker_auth", started_at, ok=False, error=msg)
        steps.append(f"❌ Existing session check failed: {msg}")
        return {"ok": False, "steps": steps, "diagnostics": get_broker_session_diagnostics()}
    except Exception as exc:
        _mark_health("REST", "ERROR", detail=str(exc))
        steps.append(f"❌ Existing session exception: {exc}")
        return {"ok": False, "steps": steps, "diagnostics": get_broker_session_diagnostics()}

# ══════════════════════════════════════════════════════════════════════════════
# SAFE API CALL WRAPPER
# ══════════════════════════════════════════════════════════════════════════════
def _is_rate_limit(text: str) -> bool:
    t = (text or "").lower()
    return "exceeding access rate" in t or "access denied" in t or "rate" in t or "429" in t

def _safe_call(fn, *args, max_retries: int = 4, context: str = "", **kwargs):
    if _CIRCUIT.is_open():
        _mark_health("REST", "RATE_LIMITED", detail="circuit_open")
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
                    _mark_health("REST", "RATE_LIMITED", detail=msg)
                    _log(f"[RateLimit] {context}: {msg}")
                    continue
                if result.get("status") is False:
                    last_err = result.get("message", "status=False")
                    if "token" in last_err.lower() and ("invalid" in last_err.lower() or "expired" in last_err.lower()):
                        _mark_health("AUTH", "INVALID", detail=last_err)
                    else:
                        _mark_health("REST", "ERROR", detail=last_err)
                    _log(f"[APIError] {context}: {last_err}")
                    return None, last_err

            _CIRCUIT.record_success()
            _mark_health("REST", "HEALTHY")
            return result, None

        except Exception as e:
            last_err = str(e)
            if _is_rate_limit(last_err):
                _CIRCUIT.record_failure(last_err)
                _RATE_LIMITER.set_rate(0.35)
                _mark_health("REST", "RATE_LIMITED", detail=last_err)
                continue
            if "token" in last_err.lower() and ("invalid" in last_err.lower() or "expired" in last_err.lower()):
                _mark_health("AUTH", "INVALID", detail=last_err)
            else:
                _mark_health("REST", "ERROR", detail=last_err)
            _log(f"[Exception] {context}: {last_err}")
            return None, last_err

    _CIRCUIT.record_failure(last_err)
    if _is_rate_limit(last_err):
        _mark_health("REST", "RATE_LIMITED", detail=last_err)
    else:
        _mark_health("REST", "ERROR", detail=last_err)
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

def _current_ist() -> datetime:
    return datetime.now(IST)

def _timeframe_interval_seconds(timeframe_key: str) -> int:
    return {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800}.get(timeframe_key, 300)

def _history_required_candles(timeframe_key: str) -> int:
    return 50 if timeframe_key in ("1m", "3m", "5m") else 20

def _get_live_buffer_df(symbol_name: str, timeframe_key: str) -> pd.DataFrame:
    key = (symbol_name.upper(), timeframe_key)
    with _CANDLE_CACHE_LOCK:
        cached = _CANDLE_CACHE.get(key)
        if cached is not None and not cached.empty:
            return cached.copy()
    return pd.DataFrame()

def _read_persisted_db_df(symbol_name: str, timeframe_key: str = "1D") -> pd.DataFrame:
    info = resolve_symbol_info(symbol_name)
    if not info:
        return pd.DataFrame()
    try:
        conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
        table_name = f"history_{info['token']}_{timeframe_key}"
        df = pd.read_sql(f'SELECT timestamp, open, high, low, close, volume FROM "{table_name}"', conn)
        conn.close()
        if df.empty:
            return pd.DataFrame()
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        df.set_index("timestamp", inplace=True)
        return df
    except Exception:
        return pd.DataFrame()

def _closed_candle_df(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.copy()
    if "is_closed" in out.columns:
        out = out[out["is_closed"] != False]
    return out

def _latest_closed_timestamp(df: pd.DataFrame):
    closed = _closed_candle_df(df)
    if closed.empty:
        return None
    try:
        return pd.Timestamp(closed.index[-1])
    except Exception:
        return None

def _expected_latest_closed_timestamp(market_time: datetime, timeframe_key: str):
    current_open = _floor_candle_timestamp(pd.Timestamp(market_time).tz_localize(None), timeframe_key)
    expected = current_open - pd.Timedelta(seconds=_timeframe_interval_seconds(timeframe_key))
    session_open = pd.Timestamp(market_time.date()) + pd.Timedelta(hours=MARKET_OPEN_TIME[0], minutes=MARKET_OPEN_TIME[1])
    if expected < session_open:
        return None
    return expected

def detect_missing_closed_candles(
    closed_candle_timestamps,
    timeframe: str,
    market_time: datetime,
    session_open_time=None,
    session_close_time=None,
    grace_seconds: int = 15,
    tick_activity=None,
):
    ts_now = pd.Timestamp(market_time)
    if ts_now.tzinfo is None:
        ts_now = ts_now.tz_localize(IST)
    ts_now_naive = ts_now.tz_localize(None)
    current_open_bucket = _floor_candle_timestamp(ts_now_naive, timeframe)
    interval = pd.Timedelta(seconds=_timeframe_interval_seconds(timeframe))
    expected_latest_closed = current_open_bucket - interval
    session_open_time = session_open_time or (pd.Timestamp(ts_now_naive.date()) + pd.Timedelta(hours=MARKET_OPEN_TIME[0], minutes=MARKET_OPEN_TIME[1]))
    session_close_time = session_close_time or (pd.Timestamp(ts_now_naive.date()) + pd.Timedelta(hours=MARKET_CLOSE_TIME[0], minutes=MARKET_CLOSE_TIME[1]))
    if expected_latest_closed < session_open_time or ts_now_naive > session_close_time + pd.Timedelta(seconds=grace_seconds):
        expected_latest_closed = None

    normalized = sorted({pd.Timestamp(x).tz_localize(None) if pd.Timestamp(x).tzinfo is not None else pd.Timestamp(x) for x in list(closed_candle_timestamps or [])})
    latest_actual_closed = normalized[-1] if normalized else None
    grace_elapsed = bool(expected_latest_closed is not None and ts_now_naive >= (expected_latest_closed + interval + pd.Timedelta(seconds=grace_seconds)))
    tick_continuity_confirmed = True if tick_activity is None else bool(tick_activity)
    missing_closed: list[str] = []
    if expected_latest_closed is not None and normalized:
        present = set(normalized)
        cursor = normalized[0]
        while cursor <= expected_latest_closed:
            if cursor >= session_open_time and cursor not in present:
                missing_closed.append(cursor.strftime("%H:%M"))
            cursor += interval
    elif expected_latest_closed is not None and not normalized:
        cursor = session_open_time
        while cursor <= expected_latest_closed:
            missing_closed.append(cursor.strftime("%H:%M"))
            cursor += interval

    return {
        "expected_latest_closed": expected_latest_closed.isoformat() if expected_latest_closed is not None else None,
        "latest_actual_closed": latest_actual_closed.isoformat() if latest_actual_closed is not None else None,
        "current_open_bucket": current_open_bucket.isoformat() if current_open_bucket is not None else None,
        "missing_closed_timestamps": missing_closed,
        "gap_confirmed": bool(latest_actual_closed is not None and missing_closed and grace_elapsed and tick_continuity_confirmed),
        "grace_elapsed": grace_elapsed,
        "tick_continuity_confirmed": tick_continuity_confirmed,
    }

def _merge_authoritative_buffers(*frames: pd.DataFrame) -> pd.DataFrame:
    valid = []
    for frame in frames:
        if frame is None or frame.empty:
            continue
        out = frame.copy()
        out = out.reset_index()
        if "timestamp" not in out.columns:
            out.rename(columns={out.columns[0]: "timestamp"}, inplace=True)
        valid.append(out)
    if not valid:
        return pd.DataFrame()
    merged = pd.concat(valid, ignore_index=True)
    merged.drop_duplicates(subset=["timestamp"], keep="first", inplace=True)
    merged.sort_values("timestamp", inplace=True)
    merged.set_index("timestamp", inplace=True)
    return merged

def _buffer_has_timestamp(df: pd.DataFrame, ts: pd.Timestamp) -> bool:
    if df is None or df.empty or ts is None:
        return False
    try:
        idx = pd.Index(pd.to_datetime(df.index))
        return pd.Timestamp(ts) in idx
    except Exception:
        return False

def _missing_closed_timestamps(df: pd.DataFrame, timeframe_key: str, market_time: datetime) -> list[str]:
    result = detect_missing_closed_candles(
        closed_candle_timestamps=list(pd.to_datetime(df.index)) if df is not None and not df.empty else [],
        timeframe=timeframe_key,
        market_time=market_time,
    )
    return list(result.get("missing_closed_timestamps", []))

def _record_history_block(reason: str) -> None:
    _HISTORY_STATE["blocked_requests_by_reason"][reason] = _HISTORY_STATE["blocked_requests_by_reason"].get(reason, 0) + 1

def _log_history_decision(decision: dict) -> None:
    latest_closed = decision.get("latest_live_closed") or decision.get("latest_database_closed") or "none"
    current_open = decision.get("current_open_bucket") or "none"
    dedupe_key = f"{decision.get('symbol')}::{decision.get('timeframe')}::{decision.get('lifecycle_context')}::{decision.get('reason')}::{latest_closed}::{current_open}"
    if _HISTORY_DECISION_LOG_STATE.get(dedupe_key) == dedupe_key:
        return
    _HISTORY_DECISION_LOG_STATE.clear()
    _HISTORY_DECISION_LOG_STATE[dedupe_key] = dedupe_key
    _log(
        "[HistoryDecision] "
        f"symbol={decision.get('symbol')} timeframe={decision.get('timeframe')} "
        f"context={decision.get('lifecycle_context')} "
        f"allowed={decision.get('allowed')} reason={decision.get('reason')} "
        f"merged_count={decision.get('merged_count')} required_count={decision.get('required_count')} "
        f"latest_closed={decision.get('latest_live_closed')} current_open={decision.get('current_open_bucket')} "
        f"missing={decision.get('missing_closed_timestamps')} request_in_flight={decision.get('request_in_flight')}"
    )

def _live_buffer_state(symbol_name: str, timeframe_key: str) -> dict:
    df = _get_live_buffer_df(symbol_name, timeframe_key)
    interval = _timeframe_interval_seconds(timeframe_key)
    candle_count = len(df) if df is not None else 0
    age_seconds = 999999.0
    if df is not None and not df.empty:
        try:
            age_seconds = (_current_ist().replace(tzinfo=None) - pd.Timestamp(df.index[-1]).to_pydatetime()).total_seconds()
        except Exception:
            age_seconds = 999999.0
    return {
        "candle_count": candle_count,
        "age_seconds": age_seconds,
        "required_candles": _history_required_candles(timeframe_key),
        "interval_seconds": interval,
    }

def should_fetch_live_history(
    symbol: str,
    timeframe: str,
    purpose: str,
    lifecycle_context: HistoryLifecycleContext | str = HistoryLifecycleContext.NORMAL_LIVE,
    current_buffer_state: dict | None = None,
    market_state: dict | None = None,
    rest_health: str | None = None,
    last_request_time: str | None = None,
    market_time: datetime | None = None,
    live_buffer: pd.DataFrame | None = None,
    local_buffer: pd.DataFrame | None = None,
    database_buffer: pd.DataFrame | None = None,
    required_count: int | None = None,
    pending_requests: set[str] | None = None,
    manual_requested: bool = False,
):
    if isinstance(lifecycle_context, HistoryLifecycleContext):
        lifecycle_context = lifecycle_context
    else:
        lifecycle_context = HistoryLifecycleContext(str(lifecycle_context))
    market_time = market_time or _current_ist()
    live_buffer = live_buffer if live_buffer is not None else _get_live_buffer_df(symbol, timeframe)
    local_buffer = local_buffer if local_buffer is not None else pd.DataFrame()
    database_buffer = database_buffer if database_buffer is not None else _read_persisted_db_df(symbol, timeframe)
    current_buffer_state = current_buffer_state or _live_buffer_state(symbol, timeframe)
    market_state = market_state or {"is_market_hours": is_market_hours()}
    rest_health = rest_health or _BROKER_HEALTH.get("REST", "IDLE")
    required = int(required_count or current_buffer_state.get("required_candles", _history_required_candles(timeframe)) or _history_required_candles(timeframe))
    live_closed = _closed_candle_df(live_buffer)
    local_closed = _closed_candle_df(local_buffer)
    db_closed = _closed_candle_df(database_buffer)
    merged_closed = _merge_authoritative_buffers(live_closed, local_closed, db_closed)
    live_count = len(live_closed)
    local_count = len(local_closed)
    database_count = len(db_closed)
    merged_count = len(merged_closed)
    latest_live_closed = _latest_closed_timestamp(live_closed)
    latest_database_closed = _latest_closed_timestamp(db_closed)
    continuity = detect_missing_closed_candles(
        closed_candle_timestamps=list(pd.to_datetime(merged_closed.index)) if not merged_closed.empty else [],
        timeframe=timeframe,
        market_time=market_time,
    )
    expected_latest_closed = pd.Timestamp(continuity["expected_latest_closed"]) if continuity.get("expected_latest_closed") else None
    current_open_bucket = pd.Timestamp(continuity["current_open_bucket"]) if continuity.get("current_open_bucket") else None
    missing_closed = list(continuity.get("missing_closed_timestamps", []))
    request_key = f"{symbol.upper()}::{timeframe}"
    request_in_flight = bool(pending_requests and request_key in pending_requests)
    next_allowed_time = None
    if last_request_time:
        try:
            last_dt = pd.Timestamp(last_request_time)
            next_allowed_time = (last_dt + pd.Timedelta(seconds=_HISTORY_STATE["cooldown_per_symbol_sec"])).isoformat()
        except Exception:
            next_allowed_time = last_request_time

    decision = {
        "allowed": False,
        "reason": "NO_CONFIRMED_GAP",
        "symbol": symbol,
        "timeframe": timeframe,
        "purpose": purpose,
        "lifecycle_context": lifecycle_context.value,
        "market_open": bool(market_state.get("is_market_hours")),
        "live_count": live_count,
        "local_count": local_count,
        "database_count": database_count,
        "merged_count": merged_count,
        "required_count": required,
        "latest_live_closed": latest_live_closed.isoformat() if latest_live_closed is not None else None,
        "latest_database_closed": latest_database_closed.isoformat() if latest_database_closed is not None else None,
        "current_open_bucket": current_open_bucket.isoformat() if current_open_bucket is not None else None,
        "expected_latest_closed": continuity.get("expected_latest_closed"),
        "missing_closed_timestamps": missing_closed,
        "request_in_flight": request_in_flight,
        "last_request_time": last_request_time,
        "next_eligible_time": next_allowed_time,
    }

    if purpose not in _LIVE_HISTORY_ALLOWED_REASONS:
        decision["reason"] = "PURPOSE_NOT_APPROVED"
        return decision
    if lifecycle_context not in set(HistoryLifecycleContext):
        decision["reason"] = "INVALID_LIFECYCLE_CONTEXT"
        return decision
    if manual_requested or lifecycle_context == HistoryLifecycleContext.MANUAL_RECOVERY:
        decision["allowed"] = True
        decision["reason"] = "MANUAL_USER_RECOVERY"
        return decision
    if lifecycle_context == HistoryLifecycleContext.CACHE_RECOVERY:
        decision["allowed"] = True
        decision["reason"] = "VERIFIED_CACHE_DATA_LOSS"
        return decision
    if not market_state.get("is_market_hours"):
        decision["reason"] = "MARKET_CLOSED"
        return decision
    if request_in_flight:
        decision["reason"] = "REQUEST_ALREADY_IN_FLIGHT"
        return decision
    if last_request_time and next_allowed_time:
        try:
            if pd.Timestamp(market_time) < pd.Timestamp(next_allowed_time):
                decision["reason"] = "HISTORY_COOLDOWN"
                return decision
        except Exception:
            pass
    if rest_health == "RATE_LIMITED":
        decision["reason"] = "REST_RATE_LIMITED"
        return decision
    if lifecycle_context == HistoryLifecycleContext.STARTUP:
        if merged_count < required:
            decision["allowed"] = True
            decision["reason"] = "STARTUP_MINIMUM_WARMUP"
            return decision
        decision["reason"] = "LOCAL_CACHE_SUFFICIENT"
        return decision
    if lifecycle_context == HistoryLifecycleContext.LATE_START:
        if merged_count < required:
            decision["allowed"] = True
            decision["reason"] = "LATE_START_INITIALIZATION"
            return decision
        decision["reason"] = "LOCAL_CACHE_SUFFICIENT"
        return decision
    if lifecycle_context == HistoryLifecycleContext.NEW_CONTRACT:
        if merged_count < required:
            decision["allowed"] = True
            decision["reason"] = "NEW_CONTRACT_MINIMUM_WARMUP"
            return decision
        decision["reason"] = "LOCAL_CACHE_SUFFICIENT"
        return decision
    if lifecycle_context == HistoryLifecycleContext.NORMAL_LIVE and continuity.get("gap_confirmed"):
        decision["allowed"] = True
        decision["reason"] = "CONFIRMED_CANDLE_GAP_RECOVERY"
        return decision
    if expected_latest_closed is not None and _buffer_has_timestamp(merged_closed, expected_latest_closed):
        if latest_live_closed is not None and latest_database_closed is not None and latest_live_closed > latest_database_closed:
            decision["reason"] = "DATABASE_PERSISTENCE_LAG_ONLY"
            return decision
        decision["reason"] = "LIVE_CANDLE_PRESENT"
        return decision
    if continuity.get("expected_latest_closed") is None and current_open_bucket is not None:
        decision["reason"] = "CURRENT_CANDLE_STILL_OPEN"
        return decision
    if merged_count >= required:
        if latest_live_closed is not None and latest_database_closed is not None and latest_live_closed > latest_database_closed:
            decision["reason"] = "DATABASE_PERSISTENCE_LAG_ONLY"
            return decision
        decision["reason"] = "LIVE_BUFFER_SUFFICIENT"
        return decision
    if purpose == "CONFIRMED_CANDLE_GAP_RECOVERY":
        if continuity.get("expected_latest_closed") is None:
            decision["reason"] = "CURRENT_CANDLE_STILL_OPEN"
            return decision
        if not continuity.get("gap_confirmed"):
            if _buffer_has_timestamp(merged_closed, expected_latest_closed):
                decision["reason"] = "LIVE_CANDLE_PRESENT"
                return decision
            decision["reason"] = "NO_CONFIRMED_GAP"
            return decision
        decision["allowed"] = True
        decision["reason"] = "CONFIRMED_CANDLE_GAP_RECOVERY"
        return decision
    if purpose == "VERIFIED_CACHE_DATA_LOSS":
        decision["reason"] = "NO_CONFIRMED_GAP"
        return decision
    return decision

def fetch_and_save_historical_data(
    symbol_name: str,
    timeframe_key: str = "1D",
    days: int = 30,
    max_retries: int = 3,
    backoff_factor: float = 1.5,
    smartApi_session=None,
    purpose: str = "MANUAL_USER_RECOVERY",
    lifecycle_context: HistoryLifecycleContext | str = HistoryLifecycleContext.NORMAL_LIVE,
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

    history_key = f"{info.get('token','')}::{timeframe_key}"
    live_buffer = _get_live_buffer_df(symbol_name, timeframe_key)
    database_buffer = _read_persisted_db_df(symbol_name, timeframe_key)
    buffer_state = _live_buffer_state(symbol_name, timeframe_key)
    with _HISTORY_LOCK:
        last_request_time = _HISTORY_STATE["last_request_by_key"].get(history_key)
        decision = should_fetch_live_history(
            symbol_name,
            timeframe_key,
            purpose,
            lifecycle_context=lifecycle_context,
            current_buffer_state=buffer_state,
            market_state={"is_market_hours": is_market_hours()},
            rest_health=_BROKER_HEALTH.get("REST", "IDLE"),
            last_request_time=last_request_time,
            market_time=_current_ist(),
            live_buffer=live_buffer,
            database_buffer=database_buffer,
            required_count=buffer_state.get("required_candles"),
            pending_requests=set(_HISTORY_STATE["in_flight_keys"]),
            manual_requested=(purpose == "MANUAL_USER_RECOVERY"),
        )
        _log_history_decision(decision)
        if not decision["allowed"]:
            _record_history_block(decision["reason"])
            return False, decision["reason"]
        if _HISTORY_STATE["in_flight_request_count"] >= _HISTORY_STATE["max_in_flight"]:
            _HISTORY_STATE["rejected_duplicate_count"] += 1
            _HISTORY_STATE["duplicate_requests_blocked"] += 1
            _record_history_block("MAX_HISTORY_IN_FLIGHT_REACHED")
            return False, "MAX_HISTORY_IN_FLIGHT_REACHED"
        _HISTORY_STATE["in_flight_request_count"] += 1
        _HISTORY_STATE["in_flight_keys"].add(f"{symbol_name.upper()}::{timeframe_key}")
        _HISTORY_STATE["last_request_by_key"][history_key] = _current_ist().isoformat()
        _HISTORY_STATE["last_history_request_time"] = _HISTORY_STATE["last_request_by_key"][history_key]
        _HISTORY_STATE["last_history_request_reason"] = decision["reason"]
        _HISTORY_STATE["session_history_request_count"] += 1
        _HISTORY_STATE["history_requests_by_reason"][decision["reason"]] = _HISTORY_STATE["history_requests_by_reason"].get(decision["reason"], 0) + 1
        _HISTORY_STATE["history_requests_by_symbol"][symbol_name.upper()] = _HISTORY_STATE["history_requests_by_symbol"].get(symbol_name.upper(), 0) + 1

    sym_lock = _get_symbol_lock(info.get("token", ""))
    with sym_lock:
        _mark_health("HISTORY", "RUNNING")
        started_at = _heartbeat_start("history_scheduler")
        df = _chunked_candle_fetch(api, info, timeframe_key, days)

    if df is None or df.empty:
        with _HISTORY_LOCK:
            _HISTORY_STATE["in_flight_request_count"] = max(0, _HISTORY_STATE["in_flight_request_count"] - 1)
            _HISTORY_STATE["in_flight_keys"].discard(f"{symbol_name.upper()}::{timeframe_key}")
        _mark_health("HISTORY", "PAUSED", detail="empty_response")
        _heartbeat_end("history_scheduler", started_at, ok=False, error="empty_response")
        return False, f"No data returned for {symbol_name} [{timeframe_key}]."

    df = df.reset_index()
    df["symbol"] = symbol_name.upper()

    conn       = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
    table_name = f"history_{info['token']}_{timeframe_key}"
    df.to_sql(table_name, conn, if_exists="replace", index=False)
    conn.close()
    with _CANDLE_CACHE_LOCK:
        _CANDLE_CACHE[(symbol_name.upper(), timeframe_key)] = df.set_index("timestamp").copy()
    with _HISTORY_LOCK:
        _HISTORY_STATE["in_flight_request_count"] = max(0, _HISTORY_STATE["in_flight_request_count"] - 1)
        _HISTORY_STATE["in_flight_keys"].discard(f"{symbol_name.upper()}::{timeframe_key}")
        _HISTORY_STATE["completed_count"] += 1
        _HISTORY_STATE["last_completed_request"] = {
            "symbol": symbol_name,
            "timeframe": timeframe_key,
            "purpose": purpose,
            "rows": len(df),
            "completed_at": _current_ist().isoformat(),
        }
    _mark_health("HISTORY", "HEALTHY")
    _heartbeat_end("history_scheduler", started_at, ok=True)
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
    key = (symbol_name.upper(), timeframe_key)
    with _CANDLE_CACHE_LOCK:
        cached = _CANDLE_CACHE.get(key)
        if cached is not None and not cached.empty:
            return cached.copy()
    try:
        conn       = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
        table_name = f"history_{info['token']}_{timeframe_key}"
        df         = pd.read_sql(f'SELECT timestamp, open, high, low, close, volume FROM "{table_name}"', conn)
        conn.close()
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        df.set_index("timestamp", inplace=True)
        with _CANDLE_CACHE_LOCK:
            _CANDLE_CACHE[key] = df.copy()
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
        self._connected: bool = False
        self._ws              = None
        self._ws_available:bool = False
        self._subscription_registry: dict[str, dict] = {}
        self._status = {
            "ws_connected": False,
            "ws_generation": 0,
            "last_tick_time": None,
            "nifty_tick_age": 999.0,
            "active_ce_tick_age": 999.0,
            "active_pe_tick_age": 999.0,
            "reconnect_count": 0,
            "resubscribe_count": 0,
            "last_recovery_time": None,
            "subscribed_token_count": 0,
            "missing_token_count": 0,
        }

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
        _mark_health("WEBSOCKET", "CONNECTING")
        _log(f"[WebSocket] Started for {len(symbol_names)} symbols")
        return True

    def stop(self):
        self._active = False
        self._connected = False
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

    def get_status(self) -> dict:
        with self._lock:
            status = dict(self._status)
            status["subscribed_symbols"] = sorted(self._subscription_registry.keys())
        return status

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
                self._subscription_registry[sym.upper()] = {"token": token, "exchange": exch}
        token_list = [{"exchangeType": int(k), "tokens": sorted(set(v))} for k, v in groups.items()]
        with self._lock:
            self._status["subscribed_token_count"] = sum(len(g["tokens"]) for g in token_list)
            self._status["missing_token_count"] = 0
        return token_list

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
                with self._lock:
                    self._status["resubscribe_count"] += 1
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
                        self._status["last_tick_time"] = datetime.now(IST).isoformat()
                        if sym.startswith("NIFTY"):
                            self._status["nifty_tick_age"] = 0.0
                        elif sym.endswith("CE"):
                            self._status["active_ce_tick_age"] = 0.0
                        elif sym.endswith("PE"):
                            self._status["active_pe_tick_age"] = 0.0

                    # Update candle cache with live tick — no API call needed
                    try:
                        update_cache_tick(sym, price, raw_tick=message)
                    except Exception:
                        pass
                    _mark_health("TICKS", "FRESH")
        except Exception:
            pass

    def _on_error(self, wsapp, error):
        _log(f"[WebSocket] Error: {error}")
        _mark_health("WEBSOCKET", "ERROR", detail=str(error))

    def _on_close(self, wsapp):
        _log("[WebSocket] Connection closed")
        self._connected = False
        with self._lock:
            self._status["ws_connected"] = False
        _mark_health("WEBSOCKET", "DISCONNECTED")

    def _on_open(self, wsapp):
        """Called by SmartWebSocketV2 AFTER the connection is established.
        Subscribe tokens HERE — not before connect() — because the internal
        wsapp.send() called inside subscribe() is None until the socket opens.
        'NoneType has no attribute send' is caused by subscribing before open.
        """
        _log("[WebSocket] Connection opened — subscribing tokens")
        self._connected = True
        with self._lock:
            self._status["ws_connected"] = True
            self._status["ws_generation"] += 1
            self._status["last_recovery_time"] = datetime.now(IST).isoformat()
        _mark_health("WEBSOCKET", "CONNECTED")
        tokens = getattr(self, "_pending_tokens", [])
        if tokens:
            try:
                self._ws.subscribe("live_feed", 1, tokens)
                with self._lock:
                    self._status["resubscribe_count"] += 1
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
        while self._active and retry_count < 50:
            try:
                hb_started = _heartbeat_start("websocket")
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
                _heartbeat_end("websocket", hb_started, ok=True)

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
                _heartbeat_end("websocket", hb_started, ok=False, error=str(e))
            except Exception as e:
                _log(f"[WebSocket] Exception in thread: {e}")
                _heartbeat_end("websocket", hb_started, ok=False, error=str(e))
            finally:
                retry_count += 1
                if self._active:
                    with self._lock:
                        self._status["reconnect_count"] += 1
                        self._status["ws_connected"] = False
                    _mark_health("WEBSOCKET", "RECONNECTING")
                    _log(f"[BrokerSession] WS_RECONNECT reuse_session={_SESSION.has_valid_session()}")
                    _time.sleep(min(5 * retry_count, 30))

        _log("[WebSocket] Thread exiting")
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


_CANDLE_VOLUME_STATE: dict = {}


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


def ensure_cache_loaded(
    symbol: str,
    timeframe_key: str = "5m",
    days: int = 10,
    lifecycle_context: HistoryLifecycleContext | str = HistoryLifecycleContext.NORMAL_LIVE,
) -> bool:
    """
    Ensure the cache has recent data for symbol/TF.
    Uses the authoritative live-history decision path during live market.
    Returns True if cache was updated.
    """
    key = (symbol, timeframe_key)
    live_df = _get_live_buffer_df(symbol, timeframe_key)
    local_df = live_df.copy() if live_df is not None and not live_df.empty else pd.DataFrame()
    db_df = _read_persisted_db_df(symbol, timeframe_key=timeframe_key)
    merged_df = _merge_authoritative_buffers(live_df, local_df, db_df)
    required = _history_required_candles(timeframe_key)
    market_open = is_market_hours()
    merged_closed = _closed_candle_df(merged_df)
    if isinstance(lifecycle_context, HistoryLifecycleContext):
        lifecycle_context = lifecycle_context
    else:
        lifecycle_context = HistoryLifecycleContext(str(lifecycle_context))
    purpose_map = {
        HistoryLifecycleContext.STARTUP: "STARTUP_MINIMUM_WARMUP",
        HistoryLifecycleContext.LATE_START: "LATE_START_INITIALIZATION",
        HistoryLifecycleContext.NEW_CONTRACT: "NEW_CONTRACT_MINIMUM_WARMUP",
        HistoryLifecycleContext.NORMAL_LIVE: "CONFIRMED_CANDLE_GAP_RECOVERY",
        HistoryLifecycleContext.MANUAL_RECOVERY: "MANUAL_USER_RECOVERY",
        HistoryLifecycleContext.CACHE_RECOVERY: "VERIFIED_CACHE_DATA_LOSS",
    }
    purpose = purpose_map[lifecycle_context]
    info = resolve_symbol_info(symbol)
    history_key = f"{info.get('token','')}::{timeframe_key}" if info else None

    decision = should_fetch_live_history(
        symbol=symbol,
        timeframe=timeframe_key,
        purpose=purpose,
        lifecycle_context=lifecycle_context,
        market_state={"is_market_hours": market_open},
        market_time=_current_ist(),
        live_buffer=live_df,
        local_buffer=local_df,
        database_buffer=db_df,
        required_count=required,
        rest_health=_BROKER_HEALTH.get("REST", "IDLE"),
        last_request_time=_HISTORY_STATE["last_request_by_key"].get(history_key) if history_key else None,
        pending_requests=set(_HISTORY_STATE["in_flight_keys"]),
        manual_requested=(lifecycle_context == HistoryLifecycleContext.MANUAL_RECOVERY),
    )
    _log_history_decision(decision)

    if market_open:
        if not merged_df.empty:
            with _CANDLE_CACHE_LOCK:
                _CANDLE_CACHE[key] = merged_df.copy()
                _CACHE_LOADED[key] = datetime.now()
        if decision["allowed"]:
            fetch_and_save_historical_data(
                symbol,
                timeframe_key=timeframe_key,
                days=days,
                purpose=decision["reason"],
                lifecycle_context=lifecycle_context,
            )
        else:
            _record_history_block(decision["reason"])
    elif merged_df.empty:
        fetch_and_save_historical_data(
            symbol,
            timeframe_key=timeframe_key,
            days=days,
            purpose="STARTUP_MINIMUM_WARMUP",
            lifecycle_context=HistoryLifecycleContext.STARTUP,
        )

    final_df = _get_live_buffer_df(symbol, timeframe_key)
    if final_df is None or final_df.empty:
        final_df = _read_persisted_db_df(symbol, timeframe_key=timeframe_key)
    if final_df is not None and not final_df.empty:
        with _CANDLE_CACHE_LOCK:
            _CANDLE_CACHE[key] = final_df.copy()
            _CACHE_LOADED[key] = datetime.now()
        return True
    return False

def _floor_candle_timestamp(ts: pd.Timestamp, timeframe_key: str) -> pd.Timestamp:
    minute_map = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30}
    minutes = minute_map.get(timeframe_key, 5)
    ts = pd.Timestamp(ts)
    floored_minute = (ts.minute // minutes) * minutes
    return ts.replace(minute=floored_minute, second=0, microsecond=0, nanosecond=0)

def _seed_live_candle(df: pd.DataFrame, timeframe_key: str, ltp: float) -> pd.DataFrame:
    now_ts = _floor_candle_timestamp(pd.Timestamp.now(tz=IST).tz_localize(None), timeframe_key)
    if df is None or df.empty:
        return pd.DataFrame(
            [{
                "open": ltp,
                "high": ltp,
                "low": ltp,
                "close": ltp,
                "volume": pd.NA,
                "volume_status": "UNAVAILABLE",
                "volume_source": "NONE",
                "source": "WS",
                "is_closed": False,
            }],
            index=[now_ts],
        )
    out = df.copy()
    if "source" not in out.columns:
        out["source"] = "HISTORY"
    if "is_closed" not in out.columns:
        out["is_closed"] = True
    if "volume_status" not in out.columns:
        out["volume_status"] = "LEGACY_UNKNOWN"
    if "volume_source" not in out.columns:
        out["volume_source"] = "UNKNOWN"
    return out


def _normalize_live_volume(raw_tick: Optional[dict], state: dict) -> tuple[Any, str, str]:
    if not raw_tick:
        state["volume_status"] = "UNAVAILABLE"
        state["volume_source"] = "NONE"
        return pd.NA, "UNAVAILABLE", "NONE"

    cumulative_keys = (
        "volume_trade_for_the_day",
        "vol_traded_today",
        "exchange_volume",
        "cumulative_volume",
    )
    incremental_keys = ("last_traded_quantity", "ltq", "last_trade_quantity")

    cumulative = next((raw_tick.get(key) for key in cumulative_keys if raw_tick.get(key) is not None), None)
    if cumulative is not None:
        cumulative = int(float(cumulative))
        state["volume_source"] = "CUMULATIVE"
        last_raw = state.get("last_raw_volume")
        open_raw = state.get("candle_open_raw_volume")
        if last_raw is not None and cumulative < int(last_raw):
            state["reset_detected"] = True
            open_raw = cumulative
            state["accumulated_volume"] = 0
        if open_raw is None:
            open_raw = cumulative
        candle_volume = max(0, cumulative - int(open_raw))
        state["last_raw_volume"] = cumulative
        state["candle_open_raw_volume"] = open_raw
        state["accumulated_volume"] = candle_volume
        state["volume_status"] = "LIVE"
        return candle_volume, "LIVE", "CUMULATIVE"

    incremental = next((raw_tick.get(key) for key in incremental_keys if raw_tick.get(key) is not None), None)
    if incremental is not None:
        qty = max(0, int(float(incremental)))
        state["volume_source"] = "INCREMENTAL"
        state["accumulated_volume"] = int(state.get("accumulated_volume", 0) or 0) + qty
        state["volume_status"] = "LIVE"
        return state["accumulated_volume"], "LIVE", "INCREMENTAL"

    state["volume_status"] = "UNAVAILABLE"
    state["volume_source"] = "NONE"
    return pd.NA, "UNAVAILABLE", "NONE"


def update_cache_tick(symbol: str, ltp: float, raw_tick: Optional[dict] = None):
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
            df = _seed_live_candle(_CANDLE_CACHE.get(key), tf, ltp)
            volume_state = _CANDLE_VOLUME_STATE.setdefault(
                key,
                {
                    "last_raw_volume": None,
                    "candle_open_raw_volume": None,
                    "accumulated_volume": 0,
                    "volume_status": "UNAVAILABLE",
                    "volume_source": "NONE",
                    "reset_detected": False,
                },
            )
            try:
                now_ts = _floor_candle_timestamp(pd.Timestamp.now(tz=IST).tz_localize(None), tf)
                last = pd.Timestamp(df.index[-1])
                if now_ts > last:
                    try:
                        df.at[last, "is_closed"] = True
                        df.at[last, "source"] = str(df.at[last, "source"] or "WS")
                    except Exception:
                        pass
                    open_raw = volume_state.get("last_raw_volume")
                    volume_state["candle_open_raw_volume"] = open_raw
                    volume_state["accumulated_volume"] = 0
                    volume_state["reset_detected"] = False
                    new_row = {
                        "open": float(df.at[last, "close"]),
                        "high": ltp,
                        "low": ltp,
                        "close": ltp,
                        "volume": pd.NA,
                        "volume_status": "UNAVAILABLE",
                        "volume_source": "NONE",
                        "source": "WS",
                        "is_closed": False,
                    }
                    df.loc[now_ts] = new_row
                else:
                    if "source" not in df.columns:
                        df["source"] = "HISTORY"
                    if "is_closed" not in df.columns:
                        df["is_closed"] = True
                    df.at[last, "close"] = ltp
                    df.at[last, "source"] = "WS"
                    df.at[last, "is_closed"] = False
                    if ltp > df.at[last, "high"]:
                        df.at[last, "high"] = ltp
                    if ltp < df.at[last, "low"]:
                        df.at[last, "low"] = ltp
                volume_value, volume_status, volume_source = _normalize_live_volume(raw_tick, volume_state)
                live_row = pd.Timestamp(df.index[-1])
                df.at[live_row, "volume"] = volume_value
                df.at[live_row, "volume_status"] = volume_status
                df.at[live_row, "volume_source"] = volume_source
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
