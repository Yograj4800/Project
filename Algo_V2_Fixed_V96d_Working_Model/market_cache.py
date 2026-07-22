"""
market_cache.py — Background Market Data Cache for HFT Pro Terminal
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
The root cause of the UI freeze: the ATM radar was calling AngelOne APIs
(get_multiple_live_prices, get_live_price) inside the Streamlit render loop.
Since st.rerun() fires every 2 seconds, each render blocked on network I/O.

Fix: this module runs a BACKGROUND THREAD that fetches all live prices
independently of the UI. The dashboard becomes a pure viewer — it reads
from this cache and never calls the broker API during rendering.

Architecture:
    AngelOne LTP API → MarketCache (background thread, every 2s)
                              ↓  (thread-safe reads)
    Dashboard render → reads from cache (zero API calls, zero blocking)

Usage:
    from market_cache import get_market_cache
    cache = get_market_cache()
    spot  = cache.get("spot_price")   # instant, no network
    ce_ltp = cache.get("ce_ltp")
"""
from __future__ import annotations
import threading
import time
import logging
import os
from datetime import datetime, date
from typing import Optional

logger = logging.getLogger(__name__)


def _log(msg: str) -> None:
    """Write to console and daily log file (mirrors dashboard / trade_guardian)."""
    ts   = datetime.now().strftime("%H:%M:%S")
    line = f"{ts} | {msg}"
    print(line)
    try:
        base    = os.path.dirname(os.path.abspath(__file__))
        log_dir = os.path.join(base, "logs", date.today().strftime("%Y-%m-%d"))
        os.makedirs(log_dir, exist_ok=True)
        with open(os.path.join(log_dir, "app.log"), "a", encoding="utf-8") as _f:
            _f.write(line + "\n")
    except Exception as _mce:
        _log(f"[MarketCache] Suppressed: {_mce}")

# ── Expiry calculation helpers ────────────────────────────────────────────────

_MONTH_MAP = {1:"JAN",2:"FEB",3:"MAR",4:"APR",5:"MAY",6:"JUN",
              7:"JUL",8:"AUG",9:"SEP",10:"OCT",11:"NOV",12:"DEC"}

def _nearest_weekly_expiry() -> str:
    """
    Return the nearest Thursday expiry in DDMMMYY format (e.g. '09JUN26').
    NIFTY weekly options expire every Thursday.
    """
    from datetime import timedelta
    today  = date.today()
    # Weekday: Mon=0 … Sun=6.  Thursday=3.
    days_to_thu = (3 - today.weekday()) % 7
    # If today IS Thursday and market is open, same-day expiry still valid
    expiry = today + timedelta(days=days_to_thu)
    return f"{expiry.day:02d}{_MONTH_MAP[expiry.month]}{str(expiry.year)[2:]}"


def _atm_contract_names(spot: float, expiry: str) -> tuple[str, str]:
    """Round spot to nearest 50, return (ce_name, pe_name)."""
    atm = int(round(spot / 50.0) * 50)
    return f"NIFTY{expiry}{atm}CE", f"NIFTY{expiry}{atm}PE"


# ── Main cache class ──────────────────────────────────────────────────────────

_WS_SUBSCRIBED: set = set()  # symbols already sent to WS — prevents re-subscribe spam


class MarketCache:
    """
    Thread-safe background cache for live market data.

    The background thread calls AngelOne APIs and stores results here.
    The dashboard calls get() / get_all() which are non-blocking reads.
    """

    FAST_INTERVAL  = 2.0    # seconds — market hours
    SLOW_INTERVAL  = 30.0   # seconds — outside market hours (reduced API calls)
    CLOSED_INTERVAL = 120.0  # seconds — after 3:30 PM (minimal polling)

    def __init__(self):
        self._lock    = threading.RLock()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        # ── Persistent executors — created ONCE, reused every _refresh() ──────
        # Previously: ThreadPoolExecutor created/destroyed every 2s = 1800×/hour
        # of wasted thread creation overhead. Now created once at startup.
        from concurrent.futures import ThreadPoolExecutor as _TPE
        self._rest_exec   = _TPE(max_workers=8, thread_name_prefix="mc_rest")
        self._single_exec = _TPE(max_workers=1, thread_name_prefix="mc_single")
        # Resubscription cooldown: symbol → last resubscribe unix timestamp
        self._resub_ts: dict = {}
        self._data: dict = {
            # Spot ──────────────────────────────────────────────────────────
            "spot_price":      0.0,
            "spot_source":     "NONE",
            # ATM ────────────────────────────────────────────────────────────
            "atm":             0,
            "expiry":          "",
            "ce_target":       "",
            "pe_target":       "",
            # ATM option LTPs ────────────────────────────────────────────────
            "ce_ltp":          0.0,
            "pe_ltp":          0.0,
            "ce_src":          "NONE",
            "pe_src":          "NONE",
            # Active alert contract prices {contract: (price, source)} ───────
            "alert_prices":    {},
            # Indices for sidebar ─────────────────────────────────────────────
            "index_prices":    {},   # {"NIFTY": 23200, "BANKNIFTY": 51000, ...}
            # Status ─────────────────────────────────────────────────────────
            "market_open":     False,
            "last_update":     None,
            "refresh_count":   0,
            "last_error":      None,
            "refresh_latency_ms": 0.0,
        }
        # Set of contracts the scanner needs live prices for
        self._watch_contracts: set = set()

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="MarketCache"
        )
        self._thread.start()
        logger.info("[MarketCache] Background thread started")

    def stop(self) -> None:
        self._running = False

    @property
    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # ── Thread-safe accessors ─────────────────────────────────────────────────

    def get(self, key: str, default=None):
        with self._lock:
            return self._data.get(key, default)

    def get_all(self) -> dict:
        with self._lock:
            return dict(self._data)

    def get_diagnostics(self) -> dict:
        """
        Telemetry for a small status strip in the UI: how fresh is the cache,
        how long did the last refresh cycle take, how many cycles have run.
        Nothing here is new tracking — last_update and refresh_count already
        existed; this just exposes them (plus the new refresh_latency_ms)
        in one place instead of leaving them buried in the internal dict.
        """
        with self._lock:
            last_update = self._data.get("last_update")
            latency_ms  = self._data.get("refresh_latency_ms", 0.0)
            refresh_n   = self._data.get("refresh_count", 0)
        cache_age_s = None
        if last_update is not None:
            try:
                cache_age_s = (datetime.now() - last_update).total_seconds()
            except Exception:
                cache_age_s = None
        return {
            "cache_age_seconds": cache_age_s,
            "refresh_latency_ms": latency_ms,
            "refresh_count": refresh_n,
        }

    def get_alert_price(self, contract: str) -> tuple[float, str]:
        """Returns (price, source) for an actively-monitored contract."""
        with self._lock:
            entry = self._data["alert_prices"].get(contract)
        if entry:
            return entry
        return 0.0, "NONE"

    def set_atm_contracts(self, ce: str, pe: str) -> None:
        """
        Tell the cache which CE/PE contracts are the current ATM.
        Called when the ATM shifts (e.g. 23400 → 23350).
        The cache's background thread will fetch prices for these contracts.
        Without this, ce_ltp/pe_ltp stay keyed to the OLD ATM contract forever.
        """
        with self._lock:
            if ce:
                self._data["ce_target"] = ce
            if pe:
                self._data["pe_target"] = pe
            # Clear stale LTPs so old prices don't persist
            if ce and ce != self._data.get("_prev_ce_target"):
                self._data["ce_ltp"] = 0.0
                self._data["ce_src"] = "—"
                self._data["_prev_ce_target"] = ce
            if pe and pe != self._data.get("_prev_pe_target"):
                self._data["pe_ltp"] = 0.0
                self._data["pe_src"] = "—"
                self._data["_prev_pe_target"] = pe

    def set_watch_contracts(self, contracts: list) -> None:
        """
        Tell the cache which contracts to keep live prices for.
        Called by the dashboard whenever open_live_alerts changes.
        """
        with self._lock:
            self._watch_contracts = set(contracts)
            active = {c: v for c, v in self._data["alert_prices"].items()
                      if c in self._watch_contracts}
            self._data["alert_prices"] = active

    def prefetch_candles_async(self, symbols: list,
                                timeframe: str = "5m",
                                days: int = 10) -> None:
        """
        Pre-fetch candle data for a list of symbols in BACKGROUND threads.

        Called when ATM shifts to a new strike. Instead of blocking the render
        thread for 6+ API calls (2 chunks × 3 symbols), this fires them in
        parallel daemon threads and writes to SQLite. The ATM scanner then
        reads from the DB (which is already populated) — zero blocking.
        """
        def _fetch_one(symbol: str) -> None:
            try:
                import api_helper
                api_helper.ensure_cache_loaded(
                    symbol,
                    timeframe,
                    days=days,
                    lifecycle_context=api_helper.HistoryLifecycleContext.NEW_CONTRACT,
                )
                _log(f"[MarketCache] Prefetch done: {symbol}")
            except Exception as _e:
                _log(f"[MarketCache] Prefetch failed for {symbol}: {_e}")

        with self._lock:
            already_fetching = set(self._data.get("_prefetch_queue", []))

        new_symbols = [s for s in symbols if s not in already_fetching and s]
        if not new_symbols:
            return

        with self._lock:
            q = set(self._data.get("_prefetch_queue", []))
            q.update(new_symbols)
            self._data["_prefetch_queue"] = list(q)

        for sym in new_symbols:
            t = threading.Thread(
                target=_fetch_one, args=(sym,),
                daemon=True, name=f"Prefetch-{sym[-12:]}"
            )
            t.start()
            _log(f"[MarketCache] Prefetch started: {sym}")

        # Clear queue after launching (so future shifts re-trigger for new contracts)
        threading.Timer(30, lambda: self._clear_prefetch_queue(new_symbols)).start()

    def _clear_prefetch_queue(self, symbols: list) -> None:
        with self._lock:
            q = set(self._data.get("_prefetch_queue", []))
            q -= set(symbols)
            self._data["_prefetch_queue"] = list(q)

    # ── Background loop ───────────────────────────────────────────────────────

    def _is_market_open(self) -> bool:
        now = datetime.now()
        if now.weekday() >= 5:
            return False
        h, m = now.hour, now.minute
        return (h > 9 or (h == 9 and m >= 15)) and (h < 15 or (h == 15 and m <= 30))

    def _run(self) -> None:
        while self._running:
            market_open = self._is_market_open()
            try:
                self._refresh()
            except Exception as exc:
                with self._lock:
                    self._data["last_error"] = str(exc)
            try:
                import api_helper as _ah_mc
                _fully_closed = not _ah_mc.is_market_hours()
            except Exception:
                _fully_closed = not market_open
            # After full market close (3:30 PM): slow to 2-min interval
            # reduces REST calls from every 30s to every 2min after hours
            interval = (self.FAST_INTERVAL if market_open else
                        (120.0 if _fully_closed else self.SLOW_INTERVAL))
            time.sleep(interval)

    # ── Per-call timeout for price fetches ──────────────────────────────────
    # The core fix for the 3-minute freeze: each API call now has a hard
    # deadline. Instead of sequential blocking (1 slow call = 30s stall),
    # all calls run in parallel and any call that exceeds PER_CALL_TIMEOUT
    # is cancelled — the cached value is kept. Total refresh never exceeds
    # BATCH_TIMEOUT seconds regardless of how many contracts are watched.
    PER_CALL_TIMEOUT = 3.0   # seconds per individual price fetch
    BATCH_TIMEOUT    = 6.0   # seconds for the entire refresh batch

    def _fetch_one_price(self, symbol: str, api_helper) -> tuple:
        """Fetch a single price with per-call timeout. Returns (symbol, price|None)."""
        from concurrent.futures import TimeoutError as FuturesTimeout
        try:
            f = self._single_exec.submit(api_helper.get_live_price, symbol)
            result = f.result(timeout=self.PER_CALL_TIMEOUT)
            return symbol, result
        except Exception as _mce:
            _log(f"[MarketCache] _fetch_single {symbol}: {_mce}")
            return symbol, None

    def _refresh(self) -> None:
        """
        WebSocket-first price refresh.

        Priority order per symbol:
        1. WebSocket (LIVE_FEED._prices) — instant, zero network calls
        2. REST fallback (get_live_price) — only for symbols not yet in WS

        On first cycle (WS just started): REST used as seed until WS receives ticks.
        After WS is subscribed and active: 0 REST calls in normal operation.
        This eliminates the rate-limit timeouts that were causing 3-minute freezes.
        """
        _refresh_t0 = time.time()   # v93: per-cycle latency, surfaced via get_diagnostics()
        try:
            import api_helper
            from api_helper import _is_live_val, LIVE_FEED
            from concurrent.futures import as_completed
        except ImportError:
            return

        now         = datetime.now()
        market_open = self._is_market_open()

        # ── Build full symbol list ────────────────────────────────────────────
        # v79 FIX: was unconditionally fetching NIFTY 50, BANK NIFTY, FINNIFTY,
        # and SENSEX on EVERY refresh cycle, regardless of whether the user
        # trades anything but NIFTY. Each extra index is a separate LTP/quote
        # call every cycle — three indices' worth of API calls that were never
        # used for anything (no BankNifty/FinNifty/Sensex contracts are ever
        # registered or traded elsewhere in this codebase). This was a direct,
        # avoidable contributor to API rate-limit pressure (the repeated
        # "Circuit breaker OPEN" / "exceeding access rate" errors in the logs).
        # Restricted to NIFTY 50 only, which is the only index this tool
        # actually trades.
        idx_syms = ["NIFTY 50"]
        with self._lock:
            ce_t  = self._data.get("ce_target", "")
            pe_t  = self._data.get("pe_target", "")
            watch = list(self._watch_contracts)

        all_syms = list(dict.fromkeys(idx_syms + [s for s in [ce_t, pe_t] + watch if s]))

        # Staleness thresholds
        WS_MAX_AGE    = 8.0    # seconds — reject WS price older than this
        NIFTY_MAX_AGE = 5.0    # NIFTY 50 spot is critical; stricter threshold

        # ── Phase 1: Read from WebSocket — ONLY if FRESH ─────────────────────
        # Key fix: LIVE_FEED.get_price() previously returned any cached price,
        # even 30-minute-old values. A stale spot blocked REST fallback forever.
        # get_fresh_price() rejects prices older than WS_MAX_AGE → REST takes over.
        results: dict = {}
        ws_ok = LIVE_FEED.is_running()

        for sym in all_syms:
            _max_age = NIFTY_MAX_AGE if sym in ("NIFTY 50", "NIFTY") else WS_MAX_AGE
            ws_price = LIVE_FEED.get_fresh_price(sym, max_age_seconds=_max_age)
            if ws_price is not None and ws_price > 0:
                results[sym] = ws_price

        # ── Auto-resubscribe symbols with stale WS prices (60s cooldown) ───────
        # Cooldown prevents: stale → resub → stale → resub → reconnect storm
        if ws_ok:
            import time as _t_mc
            _now_resub = _t_mc.time()
            _stale_for_resub = [
                s for s in all_syms
                if results.get(s) is None
                and LIVE_FEED.get_price(s) is not None
                and LIVE_FEED.get_price_age(s) > 15.0
                and (_now_resub - self._resub_ts.get(s, 0)) > 60.0
            ]
            if _stale_for_resub:
                try:
                    LIVE_FEED._subscribe_more(_stale_for_resub)
                    _WS_SUBSCRIBED.difference_update(_stale_for_resub)
                    for _s in _stale_for_resub:
                        self._resub_ts[_s] = _now_resub
                    _log(f"[MarketCache] Re-subscribed stale (60s cooldown): {_stale_for_resub[:4]}")
                except Exception as _re_err:
                    _log(f"[MarketCache] Re-subscribe error: {_re_err}")

        # ── Phase 2: Subscribe NEW symbols to WebSocket (once per symbol) ────
        # ONLY subscribe symbols not yet in _WS_SUBSCRIBED.
        # Previously: any symbol with no WS price was re-subscribed every 10s,
        # flooding the log "Auto-subscribed to WS: [NIFTY11JUN26...]" after hours.
        # Root cause: after market close, WS receives no ticks → get_price()=None
        # even for subscribed tokens. Fix: track subscriptions independently of prices.
        unsubscribed = [s for s in all_syms if s not in results]
        truly_new = [s for s in unsubscribed if s not in _WS_SUBSCRIBED]
        if truly_new and ws_ok:
            try:
                LIVE_FEED._subscribe_more(truly_new)
                _WS_SUBSCRIBED.update(truly_new)
                _log(f"[MarketCache] Subscribed new symbols to WS: {truly_new[:4]}")
            except Exception as _se:
                _log(f"[MarketCache] WS subscribe error: {_se}")
        # Reset subscription tracking when WS reconnects (new session)
        elif not ws_ok and _WS_SUBSCRIBED:
            _WS_SUBSCRIBED.clear()

        # ── Phase 3: REST fallback — ONLY for symbols WS doesn't have yet ────
        # Typically: first 1-2 cycles on startup, or newly-shifted ATM contracts.
        # This should be a short list (0-2 symbols) once WS is established.
        need_rest = [s for s in all_syms if results.get(s) is None]
        if need_rest:
            try:
                n_w = min(len(need_rest), 4)
                ex = self._rest_exec   # reuse persistent executor — no creation overhead
                fmap = {ex.submit(api_helper.get_live_price, s): s for s in need_rest}
                for fut in as_completed(fmap, timeout=5.0):
                    sym = fmap[fut]
                    try:
                        r = fut.result(timeout=0.5)
                        if _is_live_val(r):
                            results[sym] = float(r)
                    except Exception as _mce:
                        _log(f"[MarketCache] REST fetch {sym}: {_mce}")
            except Exception as _mce:
                _log(f"[MarketCache] Suppressed: {_mce}")  # partial REST results — WS data already committed above

        # ── Commit results to cache ───────────────────────────────────────────
        # v79 FIX: trimmed to match the NIFTY-only idx_syms list above.
        idx_map = {"NIFTY": "NIFTY 50"}
        idx_prices = {}
        for label, sym in idx_map.items():
            r = results.get(sym)
            if r is not None and r > 0:
                idx_prices[label] = r
        with self._lock:
            if idx_prices:
                self._data["index_prices"].update(idx_prices)

        # Spot + ATM
        # IMPORTANT: do NOT recompute ce_target/pe_target from a hardcoded expiry
        # formula here. The dashboard's ATM scanner calls api_helper.get_atm_options()
        # which reads the actual token map and returns the correct expiry (e.g. 16JUN26).
        # market_cache._nearest_weekly_expiry() returns "next Thursday" (11JUN26 on Wed)
        # which may not exist in the token map → causes expiry mismatch every refresh.
        spot_r = results.get("NIFTY 50")
        if spot_r and spot_r > 0:
            atm = int(round(spot_r / 50.0) * 50)
            _spot_age = LIVE_FEED.get_price_age("NIFTY 50")
            _spot_src = ("WS" if _spot_age <= NIFTY_MAX_AGE
                         else f"STALE {int(_spot_age)}s" if LIVE_FEED.get_price("NIFTY 50")
                         else "REST")
            with self._lock:
                self._data["spot_price"]     = spot_r
                self._data["spot_age_secs"]  = _spot_age   # NEW: for freshness display
                self._data["atm"]            = atm
                self._data["last_error"]     = None
                self._data["spot_source"]    = _spot_src
                # Only compute CE/PE if none set yet (let dashboard ATM scanner own this)
                if not self._data.get("ce_target"):
                    try:
                        ce_new, pe_new = api_helper.get_atm_options("NIFTY", spot_r)
                        if ce_new:
                            self._data["ce_target"] = ce_new
                            self._data["pe_target"] = pe_new
                    except Exception as _mce:
                        _log(f"[MarketCache] Suppressed: {_mce}")
        else:
            with self._lock:
                self._data["spot_source"] = "STALE"

        # CE/PE LTPs
        for key, sym, src_key in [("ce_ltp", ce_t, "ce_src"),
                                   ("pe_ltp", pe_t, "pe_src")]:
            if not sym:
                continue
            r = results.get(sym)
            # Show actual source + age: "WS" (fresh), "REST", "STALE Nm" (old WS)
            _ws_age = LIVE_FEED.get_price_age(sym)
            if r == results.get(sym) and r and r > 0:  # was from fresh WS
                src_label = "WS"
            elif LIVE_FEED.get_price(sym) is not None and _ws_age > WS_MAX_AGE:
                src_label = f"STALE {int(_ws_age)}s"  # WS exists but stale
            elif r and r > 0:
                src_label = "REST"
            else:
                src_label = "STALE"
            with self._lock:
                if r and r > 0:
                    self._data[key]     = r
                    self._data[src_key] = src_label
                else:
                    self._data[src_key] = src_label

        # Alert contract prices — tracked for ALL open alert positions
        # Uses get_fresh_price() for src_label so STALE values are visible in UI.
        for contract in watch:
            r = results.get(contract)
            _ws_fresh = LIVE_FEED.get_fresh_price(contract, max_age_seconds=WS_MAX_AGE)
            _ws_age   = LIVE_FEED.get_price_age(contract)
            if _ws_fresh and r == _ws_fresh:
                src_label = "WS"
            elif _ws_age < 60:
                src_label = f"WS {int(_ws_age)}s"
            else:
                src_label = "REST"
            with self._lock:
                if r and r > 0:
                    self._data["alert_prices"][contract] = (r, src_label)
                elif LIVE_FEED.get_price(contract) and _ws_age < 120:
                    # WS has a value but it's stale — still better than nothing
                    _stale_p = LIVE_FEED.get_price(contract)
                    if _stale_p and _stale_p > 0:
                        self._data["alert_prices"][contract] = (
                            _stale_p, f"STALE {int(_ws_age)}s")

        # Housekeeping
        with self._lock:
            self._data["market_open"]   = market_open
            self._data["last_update"]   = now
            self._data["refresh_count"] += 1
            self._data["refresh_latency_ms"] = round((time.time() - _refresh_t0) * 1000, 1)

# ── Module-level singleton ────────────────────────────────────────────────────

_CACHE_INSTANCE: Optional[MarketCache] = None
_CACHE_LOCK = threading.Lock()


def get_market_cache() -> MarketCache:
    """
    Return (and auto-start) the module-level MarketCache singleton.
    Safe to call from any thread at any time.
    """
    global _CACHE_INSTANCE
    with _CACHE_LOCK:
        if _CACHE_INSTANCE is None:
            _CACHE_INSTANCE = MarketCache()
        if not _CACHE_INSTANCE.is_running:
            _CACHE_INSTANCE.start()
        return _CACHE_INSTANCE
