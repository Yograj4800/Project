"""
trade_guardian.py — Trade Guardian Bot System
═══════════════════════════════════════════════════════════════════════════════
Architecture: one daemon thread per active alert.
Each guardian owns its trade's memory, monitors health independently, and
pushes actions to a shared queue which the dashboard reads on every render.

Design:
  Market Feed → Event Queue → GuardianManager → Guardian#1 Guardian#2 ...
                                                      ↓
                                                 Action Queue
                                                      ↓
                                            Dashboard (on every render)
                                                      ↓
                                            Update open_live_alerts
"""

import threading
import queue
import time
import sys
import os
from datetime import datetime, timedelta
from dataclasses import dataclass, field
from typing import Optional, Dict, List, Any

# ── Module-level logger ─────────────────────────────────────────────────────
# Needed by _GuardianWatchdog and any other module-level code.
# Writes to the same daily log file as dashboard.py.

def _log(msg: str) -> None:
    """Write to console and daily log file."""
    import os as _os, datetime as _dt
    _ts   = _dt.datetime.now().strftime("%H:%M:%S")
    _line = f"{_ts} | {msg}"
    print(_line)
    try:
        _base    = _os.path.dirname(_os.path.abspath(__file__))
        _log_dir = _os.path.join(_base, "logs", _dt.date.today().strftime("%Y-%m-%d"))
        _os.makedirs(_log_dir, exist_ok=True)
        with open(_os.path.join(_log_dir, "app.log"), "a", encoding="utf-8") as _f:
            _f.write(_line + "\n")
    except Exception:
        pass  # logging must never crash the guardian


# Notification system (optional — graceful fallback if unavailable)
try:
    from notifications import get_notification_manager, calculate_thesis_integrity
    NOTIFICATIONS_AVAILABLE = True
except ImportError:
    NOTIFICATIONS_AVAILABLE = False
    def get_notification_manager(**kw): return None
    def calculate_thesis_integrity(*a, **kw): return {"integrity_pct": 100, "should_exit": False, "now_failing": []}

# ── Broker Charges ─────────────────────────────────────────────────────────

NIFTY_LOT_SIZE    = 75
BANKNIFTY_LOT_SIZE = 15
FINNIFTY_LOT_SIZE  = 40


def calculate_fo_charges(entry_price: float, exit_price: float,
                          lots: int = 1, lot_size: int = 75) -> dict:
    """
    AngelOne F&O charge schedule (verified 2025-2026).
    ─────────────────────────────────────────────────
    Brokerage          ₹20 flat per executed order (both sides = ₹40)
    STT                0.0625% on sell side premium
    Exchange (NSE)     0.053% of premium turnover
    SEBI               ₹10/crore = 0.0001% of turnover
    GST                18% on (brokerage + exchange + SEBI)
    Stamp Duty         0.003% on buy side

    CRITICAL INSIGHT:
    For ₹200 option, 1 lot (75 units), round-trip charges ≈ ₹76.
    Exit at +0.1% (current break-even SL placement) = gross ₹15, net -₹61.
    Actual break-even ≈ 0.51% above entry.
    """
    buy_value  = float(entry_price) * lot_size * lots
    sell_value = float(exit_price)  * lot_size * lots
    turnover   = buy_value + sell_value

    brokerage = 20.0 * 2                           # ₹20 × 2 orders
    stt       = 0.000625  * sell_value             # 0.0625% on sell
    exchange  = 0.00053   * turnover               # 0.053% both sides
    sebi      = 0.000001  * turnover               # ₹10/crore
    gst       = 0.18 * (brokerage + exchange + sebi)
    stamp     = 0.00003   * buy_value              # 0.003% on buy
    total     = brokerage + stt + exchange + sebi + gst + stamp

    per_unit  = total / (lots * lot_size)
    be_price  = float(entry_price) + per_unit

    return {
        "brokerage":       round(brokerage, 2),
        "stt":             round(stt, 2),
        "exchange":        round(exchange, 2),
        "sebi":            round(sebi, 2),
        "gst":             round(gst, 2),
        "stamp":           round(stamp, 2),
        "total":           round(total, 2),
        "per_unit":        round(per_unit, 4),
        "breakeven_price": round(be_price, 2),
        "breakeven_pct":   round(per_unit / float(entry_price) * 100, 4),
    }


# ── Snapshot dataclass ──────────────────────────────────────────────────────

@dataclass
class HealthSnapshot:
    timestamp:   datetime
    live_price:  float
    pnl_pct:     float
    health:      int
    survival:    float
    pe_threat:   int
    bull_army:   int
    bear_army:   int
    advantage:   int
    action:      str
    reason:      str
    new_sl:      Optional[float] = None
    charges_breakeven: float = 0.0
    # Early Decay Detector fields
    decay_score:  int   = 0
    decay_label:  str   = "Healthy"
    decay_exit:   bool  = False


@dataclass
class GuardianAction:
    contract:    str
    action:      str   # EXIT_PROFIT | EXIT_EVEN | TRAIL_SL | TRAIL_TARGET | MONITOR | HOLD
    survival:    float
    live_price:  float
    new_sl:      Optional[float]
    reason:      str
    timestamp:   datetime
    charges_total: float = 0.0
    charges_breakeven: float = 0.0
    urgency:     str = "LOW"
    new_target:  Optional[float] = None


# ── Market Battlefield Engine ───────────────────────────────────────────────

def calculate_market_battlefield(ce_df, pe_df) -> dict:
    """
    Measures the Bull Army vs Bear Army strength in real-time.

    Bull Army  = CE OI + CE Delta + CE Gamma + CE Volume
    Bear Army  = PE OI + PE Delta + PE Gamma + PE Volume

    Advantage = Bull - Bear

    When Advantage shrinks rapidly, the guardian alerts BEFORE price reverses.
    """
    empty = {"bull_army": 50, "bear_army": 50, "advantage": 0,
             "summary": "Battlefield: insufficient data"}
    if ce_df is None or pe_df is None:
        return empty
    if len(ce_df) < 14 or len(pe_df) < 14:
        return empty

    try:
        sys.path.insert(0, os.path.dirname(__file__))
        from market_intelligence import (analyze_oi_activity,
                                          calculate_trade_confidence,
                                          calculate_trend_strength)

        ce_cf   = calculate_trade_confidence(ce_df, option_type="CE")
        pe_cf   = calculate_trade_confidence(pe_df, option_type="PE")
        ce_bull = ce_cf.get("confidence", 50)
        pe_bear = pe_cf.get("confidence", 50)

        # Additional: ADX comparison
        ce_adx = float(ce_df['close'].diff().abs().rolling(14).mean().iloc[-1] or 0)
        pe_adx = float(pe_df['close'].diff().abs().rolling(14).mean().iloc[-1] or 0)
        ce_adx_norm = min(100, ce_adx)
        pe_adx_norm = min(100, pe_adx)

        # Composite army strength (0-100)
        bull_army = int((ce_bull * 0.7 + ce_adx_norm * 0.3))
        bear_army = int((pe_bear * 0.7 + pe_adx_norm * 0.3))
        advantage = bull_army - bear_army

        if   advantage >= 30: verdict = "Bulls dominant"
        elif advantage >= 10: verdict = "Bulls ahead"
        elif advantage >= -10: verdict = "Battlefield balanced"
        elif advantage >= -30: verdict = "Bears ahead"
        else:                  verdict = "Bears dominant"

        return {
            "bull_army":  bull_army,
            "bear_army":  bear_army,
            "advantage":  advantage,
            "verdict":    verdict,
            "summary": (
                f"Bull Army {bull_army} vs Bear Army {bear_army} | "
                f"Advantage {advantage:+d} ({verdict})"
            ),
        }
    except Exception as e:
        return {**empty, "summary": f"Battlefield error: {e}"}


# ── Trade Guardian Bot ──────────────────────────────────────────────────────

class TradeGuardianBot(threading.Thread):
    """
    A per-alert daemon thread that continuously monitors its trade's health.

    Every CHECK_INTERVAL seconds it:
      1. Fetches live price
      2. Runs Trade Protection Engine (health, survival, charges-aware break-even)
      3. Checks PE Threat (bidirectional balance)
      4. Runs Market Battlefield Engine (Bull vs Bear)
      5. Pushes action to action_queue if intervention needed
    """

    # v75 FIX: reduced from 5s to 1s for near-tick-by-tick responsiveness.
    # NOTE: AngelOne WebSocket ticks can arrive sub-second during active
    # trading, faster than any safe polling loop can match — true tick-event
    # binding would need a pub/sub hook in LIVE_FEED (api_helper.py), which
    # does not currently exist (it is poll-based: get_price/get_fresh_price).
    # 1s is the practical floor: _get_live_price() is cheap (in-memory cache
    # read, no API call), but each cycle also runs Trend Energy, Health,
    # Battlefield and Momentum Decay calculations on a candle dataframe —
    # going faster than ~1s per guardian thread risks CPU contention if
    # several alerts are open simultaneously (e.g. with Max Positions raised).
    CHECK_INTERVAL = 1      # seconds between health checks (was 5)
    MAX_HISTORY    = 100    # keep last N snapshots

    def __init__(self, contract: str, entry_price: float, entry_snapshot: dict,
                 strategy: str, action_queue: queue.Queue,
                 lots: int = 1, lot_size: int = 75,
                 opposite_contract: str = ""):
        super().__init__(
            daemon=True,
            name=f"Guardian-{contract[-8:].replace(' ','_')}"
        )
        self.contract          = contract
        self.entry_price       = float(entry_price)
        self.entry_snapshot    = entry_snapshot or {}
        self.strategy          = strategy
        self.action_queue      = action_queue
        self.lots              = lots
        self.lot_size          = lot_size
        self.opposite_contract = opposite_contract

        # ── Partial Profit Booking ─────────────────────────────────────────
        # When enabled: sell partial_booking_pct% of position at target1_price,
        # then lock SL to entry and let Guardian manage the remaining position.
        self.partial_booking_enabled = False   # set via start_guardian()
        self.partial_booking_pct     = 50      # % to exit at Target 1
        self.partial_booking_done    = False   # True after first partial fires
        self.target1_price           = 0.0     # set from alert target price
        self.original_lots           = lots    # remember full position size

        # ── Trailing Target / Trailing SL ────────────────────────────────────
        # Built per explicit request: instead of requiring price to cover the
        # full distance to a single static target (the old IndexDriven formula
        # set targets as far as 3x entry — unrealistic for most moves), start
        # with a much closer target and, once price has covered most of the
        # way there, push the target further out AND pull the SL up to lock
        # in a portion of the gain made so far. Repeats every time price
        # advances into range of the (now further) target, so a strong trade
        # keeps getting room to run while a stalling one keeps its locked-in
        # profit protected.
        self.trail_enabled            = True
        self.TRAIL_TRIGGER_PCT        = 0.60   # extend once price covers 60% of the distance to target
        self.TRAIL_EXTENSION_STEP_PCT = 0.60   # each extension adds 60% of the ORIGINAL entry→target distance
        self.TRAIL_SL_LOCK_PCT        = 0.50   # each extension locks in 50% of the gain made so far
        self._initial_target_price    = 0.0    # snapshot of the target before any trailing, for step sizing

        self._stop_event    = threading.Event()
        self.health_history: List[HealthSnapshot] = []
        self.created_at     = datetime.now()
        self.last_snapshot: Optional[HealthSnapshot] = None
        self.current_sl     = 0.0   # tracks SL as guardian updates it
        self.check_count    = 0

        # Precompute charges at entry price (approximate)
        self._charges = calculate_fo_charges(entry_price, entry_price,
                                              lots, lot_size)

        # Price source tracking (LIVE / DB / STALE(Nm) / FROZEN)
        self._price_source: str  = "UNKNOWN"
        self._price_stale:  bool = False

        # Notification state
        self._last_health        = 100
        self._last_pe_threat     = 50
        self._entry_notified     = False
        self._entry_factors_snap: dict = {}   # set by caller for Thesis Integrity

        # Guardian Authority Mode — when True, guardian EXECUTES exits directly
        # instead of just pushing to the action queue.
        # Trigger thresholds (per reviewer's "Guardian Authority Mode"):
        self.authority_mode       = True   # backend-owned default; dashboard may display but should not own it
        self.auth_health_thresh   = 40      # exit if health drops below this
        self.auth_pe_thresh       = 70      # exit if PE threat exceeds this
        self.auth_thesis_thresh   = 50      # exit if thesis integrity drops below this
        self.auth_advantage_thresh= 10      # exit if battlefield advantage drops below this

    # ── Public API ──────────────────────────────────────────────────────────

    def stop(self):
        """Signal the guardian to stop gracefully."""
        self._stop_event.set()

    @property
    def is_stopped(self) -> bool:
        return self._stop_event.is_set()

    @property
    def runtime_seconds(self) -> float:
        return (datetime.now() - self.created_at).total_seconds()

    def get_status(self) -> dict:
        snap = self.last_snapshot
        return {
            "contract":     self.contract,
            "running":      self.is_alive() and not self.is_stopped,
            "checks":       self.check_count,
            "runtime_min":  round(self.runtime_seconds / 60, 1),
            "health":       snap.health       if snap else 100,
            "survival":     snap.survival     if snap else 100,
            "pe_threat":    snap.pe_threat    if snap else 50,
            "bull_army":    snap.bull_army    if snap else 50,
            "bear_army":    snap.bear_army    if snap else 50,
            "advantage":    snap.advantage    if snap else 0,
            "action":       snap.action       if snap else "HOLD",
            "live_price":   snap.live_price   if snap else self.entry_price,
            "pnl_pct":      snap.pnl_pct      if snap else 0.0,
            "charges_be":   self._charges["breakeven_price"],
            "history_count": len(self.health_history),
            "decay_score":  snap.decay_score  if snap else 0,
            "decay_label":  snap.decay_label  if snap else "Healthy",
            "decay_exit":   snap.decay_exit   if snap else False,
        }

    # ── Thread body ─────────────────────────────────────────────────────────

    def run(self):
        while not self._stop_event.is_set():
            try:
                self._check_and_act()
            except Exception as _exc_294:
                _log(f"[Guardian] _exc_294: {_exc_294} | while not self._stop_event.is_set(): try")
            self._stop_event.wait(self.CHECK_INTERVAL)

    def _check_and_act(self):
        self.check_count += 1

        # ── Get live price ─────────────────────────────────────────────────
        live_price = self._get_live_price()
        if not live_price or live_price <= 0:
            return

        # ── Get candle data ────────────────────────────────────────────────
        df = self._get_df(self.contract)
        if df is None or df.empty:
            return

        opp_df = self._get_df(self.opposite_contract) if self.opposite_contract else None

        # ── Compute charges-aware break-even ──────────────────────────────
        ch = calculate_fo_charges(self.entry_price, live_price,
                                   self.lots, self.lot_size)
        be_price = ch["breakeven_price"]

        # ── Health engines ─────────────────────────────────────────────────
        health      = 70   # defaults (fail-open)
        rev_prob    = 30
        te_energy   = 50
        gamma_px    = 50
        pe_threat   = 50
        bull_army   = 50
        bear_army   = 50
        advantage   = 0

        try:
            from market_intelligence import (calculate_alert_health,
                                              calculate_trend_energy,
                                              evaluate_trade_survival)
            te   = calculate_trend_energy(df)
            te_energy = te.get("energy", 50)

            if self.entry_snapshot:
                hr = calculate_alert_health(
                    self.entry_snapshot, df.tail(30),
                    trade_type="BUY", live_price=live_price
                )
                health   = hr.get("health",   70)
                rev_prob = max(0, 100 - health)
        except Exception as _exc_342:
            _log(f"[Guardian] _exc_342: {_exc_342} | ) health   = hr.get(health,   70) rev_")

        try:
            battlefield = calculate_market_battlefield(df, opp_df)
            bull_army   = battlefield["bull_army"]
            bear_army   = battlefield["bear_army"]
            advantage   = battlefield["advantage"]
            pe_threat   = bear_army
        except Exception as _exc_351:
            _log(f"[Guardian] _exc_351: {_exc_351} | bear_army   = battlefield[bear_army] a")

        # ── Early Decay Detector ───────────────────────────────────────────
        # Track slopes of Delta, Gamma, Volume, OI, Trend Energy every 5s.
        # decay_score > 70 = trade dying before price shows it.
        decay_score = 0
        decay_label = "Healthy"
        decay_exit  = False
        try:
            from market_intelligence import calculate_momentum_decay
            decay_res   = calculate_momentum_decay(df)
            decay_score = decay_res.get("decay_score", 0)
            decay_label = decay_res.get("label", "Healthy")
            decay_exit  = decay_res.get("exit_signal", False)
        except Exception as _exc_366:
            _log(f"[Guardian] _exc_366: {_exc_366} | decay_score = decay_res.get(decay_score")

        # ── Skip health/survival when price is stale (>5 min old) ────────
        # Exits triggered on a 30-minute-old price will be wrong.
        # Push PRICE_STALE action to alert the dashboard, then return.
        #
        # v96c FIX: Exception for Authority Mode emergency exit.
        # Previously, _price_stale=True returned unconditionally, which meant
        # Authority Mode could NEVER fire at market close / low-liquidity periods
        # when WS slows — exactly when protective exits are most critical.
        # live_price here is the last known close (DB fallback) — a reasonable
        # approximation for emergency exit sizing. Allow authority_mode to fire
        # even on stale price when health is critically low (< 25, double the
        # normal 40 threshold) to prevent catastrophic runaway losses.
        _is_price_stale = getattr(self, "_price_stale", False)
        if _is_price_stale:
            _emergency_authority_exit = (
                self.authority_mode
                and live_price > 0
                and int(health) < 25   # double-critical threshold
            )
            if not _emergency_authority_exit:
                try:
                    self.action_queue.put_nowait(GuardianAction(
                        contract  = self.contract,
                        action    = "PRICE_STALE",
                        survival  = 50.0,
                        live_price= live_price,
                        new_sl    = None,
                        reason    = (f"Price source: {getattr(self,'_price_source','?')} "
                                     f"— health checks paused. Check API session / token."),
                        timestamp = datetime.now(),
                        urgency   = "MEDIUM",
                    ))
                except (queue.Full, Exception):
                    pass
                return   # skip all health computation on stale data
            # Fall through — authority emergency exit on last known price
            _log(f"[Guardian:{self.contract}] ⚠️ STALE PRICE emergency override — "
                 f"health={int(health)} < 25 critical, authority exit on "
                 f"last price ₹{live_price:.2f} ({getattr(self,'_price_source','?')})")


        # ── Survival score with charges-aware break-even ───────────────────
        try:
            from market_intelligence import evaluate_trade_survival
            # Confidence degrades with loss: -22% trade ≠ confidence 70
            # Use pnl-adjusted confidence: starts at 70, falls 2 pts per 1% loss
            _real_conf = max(10, min(70, 70 + pnl_pct * 2))   # pnl_pct is negative when losing
            tpe = evaluate_trade_survival(
                entry_price   = self.entry_price,
                current_price = live_price,
                health_score  = health,
                reversal_prob = rev_prob,
                confidence    = _real_conf,
                trend_energy  = te_energy,
                gamma_score   = gamma_px,
                atr           = 0,
                bars_held     = int(self.runtime_seconds / 300),  # approx bars
                charges_per_unit = ch["per_unit"],
            )
            survival = tpe["survival_score"]
            action   = tpe["action"]
            reason   = tpe["reason"]
            new_sl   = tpe.get("new_sl")

            # Override: ensure new_sl is NEVER below charges break-even
            if new_sl and new_sl < be_price:
                new_sl = round(be_price * 1.002, 2)   # be_price + 0.2% buffer

        except Exception:
            survival, action, reason, new_sl = 70, "HOLD", "No data", None

        pnl_pct = (live_price - self.entry_price) / self.entry_price * 100

        # ── Expiry day forced exit ─────────────────────────────────────────
        # On expiry day (contract name contains today's date like "09JUN26"),
        # after 14:45 IST, if option has lost >80% it's going to zero.
        # Override survival to force exit recommendation regardless of health.
        _ist_now    = datetime.now()
        _today_str  = _ist_now.strftime("%d%b%y").upper()   # e.g., "09JUN26"
        _is_expiry  = _today_str in self.contract.upper()
        if _is_expiry and _ist_now.hour >= 14 and _ist_now.minute >= 45:
            if pnl_pct <= -80:
                # Hard-override: survival → 0, action → EXIT_LOSS
                survival = max(0.0, survival * 0.2)
                action   = "EXIT_LOSS"
                reason   = (
                    f"⏰ EXPIRY DECAY: -{abs(pnl_pct):.0f}% at {_ist_now.strftime('%H:%M')} "
                    f"on expiry day. Option going to zero — exit now."
                )
            elif pnl_pct <= -60 and _ist_now.hour >= 15:
                # After 3pm, any -60% is unrecoverable on expiry
                survival = max(0.0, survival * 0.4)
                if action == "HOLD":
                    action = "EXIT_LOSS"
                    reason = (f"⏰ Expiry hour exit: -{abs(pnl_pct):.0f}% at {_ist_now.strftime('%H:%M')}")

        # ── Emergency override: health + PnL combined rule ─────────────────
        # evaluate_trade_survival uses confidence=70 hardcoded and survival
        # threshold was too low (32). Even with both fixed, add a safety net:
        # If health < 35 AND PnL < -15% AND survival < 55 → force EXIT_LOSS.
        # This covers cases like today: health=33, PnL=-22%, survival=44 → MONITOR.
        # The combined deterioration clearly warrants exit.
        if (int(health) < 35 and pnl_pct < -15.0 and survival < 55
                and action not in ("EXIT_PROFIT","EXIT_EVEN","EXIT_LOSS","EXIT_THESIS","EXIT_DECAY")):
            action = "EXIT_LOSS"
            reason = (f"⚠️ Emergency rule: Health {int(health)}/100 + P&L {pnl_pct:.1f}% "
                      f"+ Survival {survival:.0f}/100 — triple deterioration. "
                      f"Exit now before hitting hard SL.")
            _log(f"[Guardian] Emergency exit triggered: health={health:.0f} "
                 f"pnl={pnl_pct:.1f}% survival={survival:.0f}")

        # ── Record snapshot ────────────────────────────────────────────────
        snap = HealthSnapshot(
            timestamp=datetime.now(),
            live_price=live_price,
            pnl_pct=round(pnl_pct, 2),
            health=int(health),
            survival=round(survival, 1),
            pe_threat=int(pe_threat),
            bull_army=int(bull_army),
            bear_army=int(bear_army),
            advantage=int(advantage),
            action=action,
            reason=reason,
            new_sl=new_sl,
            charges_breakeven=be_price,
            decay_score=int(decay_score),
            decay_label=decay_label,
            decay_exit=decay_exit,
        )
        self.health_history.append(snap)
        if len(self.health_history) > self.MAX_HISTORY:
            self.health_history = self.health_history[-self.MAX_HISTORY:]
        self.last_snapshot = snap

        # ── Partial Profit Booking check ───────────────────────────────────
        # Runs BEFORE SL update so we can catch the target hit cleanly.
        # If partial fires, skip to next cycle (don't also trigger full exit).
        if self._check_partial_booking(live_price):
            return   # Partial exit queued — continue monitoring remainder

        # ── Target Trailing ───────────────────────────────────────────────
        try:
            _trail_action = self._check_target_trail(live_price)
            if _trail_action and self.action_queue:
                self.action_queue.put_nowait(_trail_action)
        except Exception as _trail_exc:
            _log(f"[Guardian:{self.contract}] Target trail error: {_trail_exc}")

        # ── Update tracked SL ─────────────────────────────────────────────
        if new_sl and new_sl > self.current_sl:
            _old_sl = self.current_sl
            self.current_sl = new_sl   # ratchet only upward
            # Notify via Telegram when SL is trailed to protect profit
            if new_sl > self.entry_price:   # only notify when in profit
                try:
                    from notifications import get_notification_manager as _gnm
                    _gnm().notify_sl_trail(
                        contract=self.contract,
                        entry_price=self.entry_price,
                        live_price=price,
                        new_sl=new_sl,
                    )
                except Exception:
                    pass

        # ── Thesis Integrity check ─────────────────────────────────────────
        thesis_exit = False
        if self._entry_factors_snap and NOTIFICATIONS_AVAILABLE:
            try:
                ct = "CE" if "CE" in self.contract.upper() else "PE"
                thesis = calculate_thesis_integrity(self._entry_factors_snap, df, ct)
                if thesis["should_exit"] and thesis["integrity_pct"] < 60:
                    thesis_exit = True
                    try:
                        ga_thesis = GuardianAction(
                            contract=self.contract, action="EXIT_THESIS",
                            survival=survival, live_price=live_price,
                            new_sl=None, reason=thesis["summary"],
                            timestamp=datetime.now(), urgency="CRITICAL"
                        )
                        self.action_queue.put_nowait(ga_thesis)
                    except queue.Full:
                        pass
            except Exception as _exc_487:
                _log(f"[Guardian] _exc_487: {_exc_487} | self.action_queue.put_nowait(ga_thesis) ")

        # ── Send notifications ─────────────────────────────────────────────
        if NOTIFICATIONS_AVAILABLE:
            try:
                nm = get_notification_manager()
                if nm:
                    # NOTE: Entry notification is sent by _register_live_alert in dashboard.py
                    # Sending it here caused a duplicate "NEW ALERT" 3-5 seconds after every
                    # registration (visible in Telegram as two back-to-back notifications,
                    # the second one with BS=0 and actual health scores from first check).
                    # DO NOT call nm.notify_entry() here.

                    # Health drop notification (>15 point drop)
                    if self._last_health - int(health) >= 15:
                        nm.notify_health_drop(
                            self.contract, int(health), self._last_health,
                            action, snap.reason[:120], round(survival, 1),
                            pe_threat=int(pe_threat),
                            live_price=live_price, entry_price=self.entry_price
                        )

                    # PE threat surge notification (>20 point increase)
                    if int(pe_threat) - self._last_pe_threat >= 20:
                        nm.notify_pe_surge(
                            self.contract, int(pe_threat), self._last_pe_threat,
                            round(survival, 1), live_price, self.entry_price
                        )

                    # Exit notifications
                    if action in ("EXIT_PROFIT","EXIT_EVEN","EXIT_LOSS") or thesis_exit:
                        nm.notify_exit(
                            self.contract, action if not thesis_exit else "EXIT_THESIS",
                            snap.reason[:120], live_price, self.entry_price,
                            round(survival, 1)
                        )

                    self._last_health    = int(health)
                    self._last_pe_threat = int(pe_threat)
            except Exception as _exc_527:
                _log(f"[Guardian] _exc_527: {_exc_527} |  self._last_health    = int(health) self")

        # ── Early Decay EXIT push ─────────────────────────────────────────
        if decay_exit and not thesis_exit:
            try:
                ga_decay = GuardianAction(
                    contract    = self.contract,
                    action      = "EXIT_DECAY",
                    survival    = survival,
                    live_price  = live_price,
                    new_sl      = None,
                    reason      = (f"Early Decay: {decay_label} ({decay_score}/100). "
                                   f"Delta/Gamma/Volume slopes all declining. "
                                   f"Trade dying before price shows it."),
                    timestamp   = datetime.now(),
                    urgency     = "HIGH" if decay_score >= 70 else "MEDIUM",
                )
                self.action_queue.put_nowait(ga_decay)
            except queue.Full:
                pass

        # ── Push action to queue (always) ────────────────────────────────
        if action in ("EXIT_PROFIT", "EXIT_EVEN", "EXIT_LOSS", "TRAIL_SL") or thesis_exit:
            _action_to_push = "EXIT_THESIS" if thesis_exit else action
            ga = GuardianAction(
                contract    = self.contract,
                action      = _action_to_push,
                survival    = survival,
                live_price  = live_price,
                new_sl      = new_sl if action == "TRAIL_SL" else None,
                reason      = reason if not thesis_exit else snap.reason[:120],
                timestamp   = datetime.now(),
                charges_total     = ch["total"],
                charges_breakeven = be_price,
                urgency     = "HIGH" if _action_to_push not in ("TRAIL_SL",) else "MEDIUM",
            )
            try:
                self.action_queue.put_nowait(ga)
            except queue.Full:
                pass

        # ── Guardian Authority Mode — DIRECT EXECUTION ───────────────────
        # When authority_mode=True, guardian doesn't just recommend — it acts.
        # Triggers: Health < 40, PE Threat > 70, Thesis Integrity < 50%,
        #           Battlefield Advantage < 10.
        if self.authority_mode and not self._stop_event.is_set():
            health_critical   = int(health)     < self.auth_health_thresh
            pe_overwhelming   = int(pe_threat)  > self.auth_pe_thresh
            advantage_lost    = int(advantage)  < self.auth_advantage_thresh
            thesis_gone       = thesis_exit

            decay_critical = decay_exit and decay_score >= 70
            should_authority_exit = (
                health_critical or pe_overwhelming or advantage_lost or thesis_gone or decay_critical
            )

            if should_authority_exit:
                trigger_reason = ", ".join(filter(None, [
                    f"Health {int(health)}<{self.auth_health_thresh}" if health_critical else "",
                    f"PE Threat {int(pe_threat)}>{self.auth_pe_thresh}" if pe_overwhelming else "",
                    f"Advantage {int(advantage)}<{self.auth_advantage_thresh}" if advantage_lost else "",
                    "Thesis broken" if thesis_gone else "",
                    f"Decay {decay_score}/100 {decay_label}" if decay_critical else "",
                ]))
                try:
                    import sys, os
                    sys.path.insert(0, os.path.dirname(__file__))
                    import api_helper
                    exec_result = api_helper.execute_market_exit(
                        self.contract, self.lots, self.lot_size,
                        entry_price=self.entry_price,
                        exit_price=live_price,
                        reason=f"Authority Mode: {trigger_reason}",
                    )
                    if exec_result.get("success"):
                        # Push EXECUTED action to queue for dashboard update
                        ga_exec = GuardianAction(
                            contract    = self.contract,
                            action      = "AUTHORITY_EXIT_EXECUTED",
                            survival    = survival,
                            live_price  = live_price,
                            new_sl      = None,
                            reason      = (f"Authority Mode EXIT: {trigger_reason} | "
                                           f"Order ID: {exec_result.get('order_id','')}"),
                            timestamp   = datetime.now(),
                            urgency     = "CRITICAL",
                        )
                        try:
                            self.action_queue.put_nowait(ga_exec)
                        except queue.Full:
                            pass
                        # Stop this guardian — trade is now closed
                        self._stop_event.set()
                except Exception as _exc_618:
                    _log(f"[Guardian] _exc_618: {_exc_618} | pass # Stop this guardian — trade is now")

    # ── Helpers ─────────────────────────────────────────────────────────────

    def _check_partial_booking(self, price: float) -> bool:
        """
        Check if partial profit booking should fire.
        Returns True if partial exit was executed (caller should skip SL update).
        Fires ONCE per trade: partial enabled + not done + price >= target1.
        After firing: lots reduced, SL locked to entry price (cost protection).
        """
        if (not self.partial_booking_enabled
                or self.partial_booking_done
                or self.target1_price <= 0
                or price < self.target1_price):
            return False

        lots_to_exit = max(1, round(self.original_lots * self.partial_booking_pct / 100))
        remaining    = self.original_lots - lots_to_exit

        if remaining < 1:
            _log(f"[Guardian:{self.contract}] Partial booking skipped "
                 f"({self.original_lots} lot total — need ≥2 for partial)")
            return False

        pnl_pct = (price - self.entry_price) / self.entry_price * 100
        pnl_rs  = (price - self.entry_price) * lots_to_exit * self.lot_size
        _log(f"[Guardian:{self.contract}] PARTIAL BOOKING @ ₹{price:.2f} "
             f"— exiting {lots_to_exit}/{self.original_lots} lots | "
             f"P&L ₹{pnl_rs:+,.0f} ({pnl_pct:+.2f}%)")

        # Execute partial exit
        try:
            import api_helper as _ah_pb
            _ah_pb.execute_market_exit(
                contract=self.contract,
                lots=lots_to_exit,
                lot_size=self.lot_size,
                entry_price=self.entry_price,
                exit_price=price,
                reason="Partial booking (Target 1)",
            )
        except Exception as _pe:
            _log(f"[Guardian:{self.contract}] Partial exit error: {_pe}")

        # Lock SL to entry (no-loss position for the remainder)
        old_sl          = self.current_sl
        self.current_sl = self.entry_price
        self.lots       = remaining
        self.partial_booking_done = True
        _log(f"[Guardian:{self.contract}] SL locked to entry ₹{self.entry_price:.2f} "
             f"(was ₹{old_sl:.2f}) — {remaining} lot(s) remain")

        # Telegram notification
        try:
            from notifications import get_notification_manager as _gnm_pb
            _nm_pb = _gnm_pb()
            _nm_pb.notify_exit(
                contract    = self.contract,
                action      = f"PARTIAL EXIT {lots_to_exit} lots ({self.partial_booking_pct}%)",
                reason      = (f"Target 1 hit ₹{price:.2f}. "
                               f"Booked {self.partial_booking_pct}% profit. "
                               f"SL locked to entry ₹{self.entry_price:.2f}. "
                               f"{remaining} lot(s) still running."),
                live_price  = price,
                entry_price = self.entry_price,
                survival    = 80,
                pnl_pct     = round(pnl_pct, 2),
                pnl_inr     = round(pnl_rs, 2),
            )
        except Exception:
            pass

        # Signal dashboard via action queue
        if self.action_queue:
            try:
                self.action_queue.put_nowait({
                    "action":          "PARTIAL_EXIT",
                    "contract":        self.contract,
                    "lots_exited":     lots_to_exit,
                    "lots_remaining":  remaining,
                    "exit_price":      price,
                    "new_sl":          self.entry_price,
                    "pnl_rs":          round(pnl_rs, 2),
                })
            except Exception:
                pass

        return True

    def _check_target_trail(self, price: float) -> Optional["GuardianAction"]:
        """
        Trailing Target + Trailing SL ratchet.

        Built per explicit request: rather than requiring price to cover the
        full distance to one static target before anything happens, this
        extends the target progressively as price proves itself, and pulls
        the SL up to lock in part of the gain each time it does — without
        ever needing a separate "anchor" variable to prevent re-firing every
        tick. The reason it's naturally self-throttling: once the target is
        extended, the SAME live price now represents a SMALLER fraction of
        the (now longer) distance to the new target, so the trigger condition
        stops being true until price genuinely advances further. No extra
        state needed beyond the target itself.

        Parameters (instance attributes, tune via start_guardian or directly):
          TRAIL_TRIGGER_PCT        — fraction of entry→target distance that
                                      must be covered before extending (0.60
                                      = extend once 60% of the way there)
          TRAIL_EXTENSION_STEP_PCT — how far to extend, expressed as a
                                      fraction of the ORIGINAL entry→target
                                      distance (kept fixed so each step is a
                                      consistent size, not a shrinking one)
          TRAIL_SL_LOCK_PCT        — fraction of the CURRENT unrealized gain
                                      to lock in as the new SL floor each time
                                      this fires (0.50 = lock half the gain)

        Returns a GuardianAction (TRAIL_TARGET) if the target/SL changed this
        cycle, else None. SL only ever ratchets upward — this method itself
        enforces that, on top of the same rule already applied elsewhere for
        the generic health-based SL trail, so the two can never fight: the
        higher of whatever either mechanism recommends always wins.
        """
        if not self.trail_enabled or self.target1_price <= 0 or self.entry_price <= 0:
            return None
        if self.target1_price <= self.entry_price:
            return None   # malformed target (e.g. SELL-side or zero) — don't trail

        if self._initial_target_price <= 0:
            self._initial_target_price = self.target1_price

        original_distance = self._initial_target_price - self.entry_price
        if original_distance <= 0:
            return None

        current_distance = self.target1_price - self.entry_price
        progress = (price - self.entry_price) / current_distance

        if progress < self.TRAIL_TRIGGER_PCT:
            return None

        old_target = self.target1_price
        new_target = round(old_target + original_distance * self.TRAIL_EXTENSION_STEP_PCT, 2)
        new_sl_floor = round(
            self.entry_price + (price - self.entry_price) * self.TRAIL_SL_LOCK_PCT, 2
        )

        self.target1_price = new_target

        sl_moved = False
        if new_sl_floor > self.current_sl:
            self.current_sl = new_sl_floor
            sl_moved = True

        _log(f"[Guardian:{self.contract}] TARGET TRAIL — price ₹{price:.2f} reached "
             f"{progress*100:.0f}% of target ₹{old_target:.2f}. Target extended to "
             f"₹{new_target:.2f}" +
             (f", SL trailed to ₹{new_sl_floor:.2f}" if sl_moved else "") + ".")

        try:
            from notifications import get_notification_manager as _gnm_tt
            _gnm_tt().notify_sl_trail(
                contract=self.contract, entry_price=self.entry_price,
                live_price=price,
                new_sl=(new_sl_floor if sl_moved else self.current_sl),
                reason=f"Target extended ₹{old_target:.2f} → ₹{new_target:.2f}",
            )
        except Exception:
            pass

        return GuardianAction(
            contract=self.contract,
            action="TRAIL_TARGET",
            survival=0.0,
            live_price=price,
            new_sl=(new_sl_floor if sl_moved else None),
            reason=(f"Target extended ₹{old_target:.2f} → ₹{new_target:.2f} "
                    f"(price reached {progress*100:.0f}% of prior target)"),
            timestamp=datetime.now(),
            new_target=new_target,
            urgency="LOW",
        )

    def _get_live_price(self) -> float:
        """
        Attempt live price via api_helper.
        Records staleness: if price is from DB (>5 min old), health checks
        are marked as LOW_CONFIDENCE to avoid triggering exits on stale data.
        """
        try:
            sys.path.insert(0, os.path.dirname(__file__))
            import api_helper
            ltp = api_helper.get_fast_live_price(self.contract)
            if ltp and float(ltp) > 0:
                self._price_source = "LIVE"
                return float(ltp)
        except Exception as _exc_636:
            _log(f"[Guardian] _exc_636: {_exc_636} | if ltp and float(ltp) > 0: self._price_s")
        # Fallback to last DB candle
        df = self._get_df(self.contract)
        if df is not None and not df.empty:
            try:
                import pandas as _pd
                _last_ts  = _pd.to_datetime(df.index[-1])
                _age_min  = (_pd.Timestamp.now() - _last_ts).total_seconds() / 60
                self._price_source = f"STALE({_age_min:.0f}m)"
                self._price_stale  = _age_min > 5
            except Exception:
                self._price_source = "DB"
                self._price_stale  = True
            return float(df['close'].iloc[-1])
        self._price_source = "UNKNOWN"
        return 0.0

    def _get_df(self, contract: str):
        if not contract:
            return None
        try:
            sys.path.insert(0, os.path.dirname(__file__))
            import api_helper
            df = api_helper.get_cached_df(contract, "5m")
            if df is not None and not df.empty:
                return df
            return api_helper.get_data_from_db(contract, "5m")
        except Exception:
            return None


# ── Guardian Manager ────────────────────────────────────────────────────────

class _GuardianWatchdog(threading.Thread):
    """
    Dedicated watchdog thread that monitors all GuardianBot threads.
    Runs independently every INTERVAL seconds. If a Guardian dies (thread
    is no longer alive), the watchdog restarts it using the last known
    entry data from the SQLite open_live_alerts table.

    Design: reads the DB directly — does NOT use Streamlit session_state
    (which is only accessible from the main render thread).
    """
    INTERVAL = 15   # seconds between health checks

    def __init__(self, manager: "GuardianManager"):
        super().__init__(daemon=True, name="GuardianWatchdog")
        self._mgr           = manager
        self._running       = True
        self.restart_count  = 0
        self._last_check    = None
        self._last_restarts: list = []   # [{contract, ts}] for dashboard display

    def stop(self) -> None:
        self._running = False

    @property
    def last_check(self):
        return self._last_check

    @property
    def recent_restarts(self) -> list:
        return list(self._last_restarts[-10:])

    def run(self) -> None:
        _log("[Watchdog] Guardian Watchdog started — interval=%ds" % self.INTERVAL)
        while self._running:
            time.sleep(self.INTERVAL)
            try:
                self._scan()
            except Exception as _we:
                _log(f"[Watchdog] Scan error: {_we}")

    def _scan(self) -> None:
        """Check every active alert; restart dead Guardians."""
        from datetime import datetime as _dt
        self._last_check = _dt.now()

        # ── Market hours gate — do NOT restart Guardians after close ─────
        try:
            import api_helper as _ah
            if not _ah.is_market_hours():
                return  # Outside market hours: silently skip scan
        except Exception:
            pass

        # v96c FIX: Sync authority_mode to ALL living bots every watchdog cycle.
        # The Streamlit sidebar sync (every page rerun) catches most cases, but
        # the watchdog runs independently in a background thread — so this covers:
        #   1. Bots that were restarted by a previous watchdog cycle (which lost
        #      authority_mode because the restart call didn't pass it — see below).
        #   2. Sessions where the sidebar hasn't re-rendered recently (e.g. the
        #      user is watching a different tab while positions are open).
        # Reads authority_mode from the module-level flag so it works from a
        # background thread without touching session_state (not thread-safe).
        try:
            import api_helper as _auth_ah
            _global_auth = getattr(_auth_ah, "_GLOBAL_AUTHORITY_MODE", False)
            with self._mgr._lock:
                for _auth_bot in self._mgr._guardians.values():
                    if _auth_bot.is_alive() and _auth_bot.authority_mode != _global_auth:
                        _auth_bot.authority_mode = _global_auth
        except Exception:
            pass

        # Read active alerts from DB (not session_state — background thread safe)
        try:
            import sqlite3, os, json
            # Use the same DB_FILE path as api_helper (supports data/ subfolder)
            try:
                import api_helper as _ah2
                _db = _ah2.DB_FILE
            except Exception:
                # Fallback: check data/ subfolder first, then root
                _base = os.path.dirname(__file__)
                _db_new = os.path.join(_base, "data", "trading_data.db")
                _db_old = os.path.join(_base, "trading_data.db")
                _db = _db_new if os.path.exists(_db_new) else _db_old

            # Run migration BEFORE querying — ensures full_state_json column exists
            # on databases created before the column was added.
            conn = sqlite3.connect(_db, timeout=3)
            _cols = {row[1] for row in conn.execute("PRAGMA table_info(open_live_alerts)")}
            if "full_state_json" not in _cols:
                conn.execute("ALTER TABLE open_live_alerts ADD COLUMN full_state_json TEXT")
                conn.commit()
                _log("[Watchdog] Migrated open_live_alerts: added full_state_json column")

            # ── Date filter: ONLY today's alerts ──────────────────────────
            # Without this, stale records from previous sessions cause the
            # Watchdog to restart Guardians for ghost trades:
            # e.g., NIFTY16JUN2623350PE entry=₹127.95 from a previous session
            # still in DB → Watchdog restarts Guardian → Telegram fires → no UI trade
            from datetime import date as _date
            _today_str = _date.today().strftime("%Y-%m-%d")
            # v79 FIX: CRITICAL — this query had NO status filter at all, so it
            # picked up CLOSED/EXPIRED rows from today and tried to keep guardians
            # alive for them forever. Sequence that was happening:
            #   1. Trade closes normally -> _close_live_alert() correctly calls
            #      gm.stop_guardian(contract) -> guardian removed from _guardians.
            #   2. DB row for that contract still exists with status='CLOSED'
            #      (rows are updated in place, never deleted) and still matches
            #      today's date filter.
            #   3. Next watchdog scan (every 15s) reads this CLOSED row, finds
            #      _guardians.get(contract) is None -> "not alive" -> restarts a
            #      brand-new guardian thread for an ALREADY-CLOSED trade.
            #   4. Some other stale-alert cleanup later removes it again
            #      ("Cleared stale alerts" in logs) -> watchdog resurrects it
            #      again 15s later -> repeat indefinitely.
            # This exactly matches the 36 "Restarted Guardian" log lines for one
            # contract, and explains active_count (ghost guardians included)
            # being higher than the actual OPEN rows shown in the alerts table.
            rows = conn.execute(
                "SELECT contract, full_state_json FROM open_live_alerts "
                "WHERE (arrival_time LIKE ? OR arrival_time IS NULL) "
                "AND status NOT IN ('CLOSED','EXPIRED','EXIT')",
                (f"{_today_str}%",)
            ).fetchall()
            if not rows:
                # Fallback: if arrival_time format doesn't match, use last_update
                rows = conn.execute(
                    "SELECT contract, full_state_json FROM open_live_alerts "
                    "WHERE (last_update LIKE ? OR (arrival_time NOT LIKE '%-%-%' AND arrival_time IS NOT NULL)) "
                    "AND status NOT IN ('CLOSED','EXPIRED','EXIT')",
                    (f"{_today_str}%",)
                ).fetchall()
            conn.close()
        except Exception as _dbe:
            _log(f"[Watchdog] DB read failed: {_dbe}")
            return

        for contract, json_str in rows:
            # Check if guardian is alive
            with self._mgr._lock:
                bot = self._mgr._guardians.get(contract)
                alive = bot is not None and bot.is_alive()

            if not alive:
                # Guardian is dead — attempt restart from saved state
                try:
                    state = json.loads(json_str) if json_str else {}
                    entry = float(state.get("Entry", 0) or 0)
                    if entry <= 0:
                        _log(f"[Watchdog] Cannot restart {contract}: no entry price")
                        continue

                    # v79 FIX: TOCTOU race — `rows` above is a SNAPSHOT read at
                    # the start of this scan. If a trade closes (and its DB row
                    # gets deleted by _close_live_alert) in the time between
                    # that snapshot read and this restart attempt, we'd be
                    # restarting a guardian for a trade that has ALREADY
                    # exited, using stale pre-close data. This is exactly what
                    # produced "Restarted Guardian... for the same trade which
                    # got exited" seconds after a normal exit. Re-check this
                    # ONE row fresh, right before acting, to close that window.
                    try:
                        _recheck_conn = sqlite3.connect(_db, timeout=3)
                        _still_open = _recheck_conn.execute(
                            "SELECT status FROM open_live_alerts WHERE contract = ?",
                            (contract,)
                        ).fetchone()
                        _recheck_conn.close()
                    except Exception:
                        _still_open = True   # fail-open: don't block a real restart on a DB hiccup
                    if _still_open is None:
                        _log(f"[Watchdog] Skipping restart for {contract} — "
                             f"row no longer exists (trade closed since scan started)")
                        continue
                    if _still_open and str(_still_open[0]).upper() in ("CLOSED", "EXPIRED", "EXIT"):
                        _log(f"[Watchdog] Skipping restart for {contract} — "
                             f"now {_still_open[0]} (closed since scan started)")
                        continue

                    opp = ""
                    if contract.upper().endswith("CE"):
                        opp = contract[:-2] + "PE"
                    elif contract.upper().endswith("PE"):
                        opp = contract[:-2] + "CE"

                    # v79 FIX: was hardcoded lots=1, lot_size=75 here too — same
                    # bug as the dashboard.py call sites. A Watchdog-restarted
                    # guardian would silently revert to 1 lot of 75 units for
                    # any subsequent exit it executes, regardless of the real
                    # position size saved in full_state_json.
                    _wd_lots     = int(state.get("_lots", 1) or 1)
                    _wd_lot_size = int(state.get("_lot_size", 75) or 75)

                    started = self._mgr.start_guardian(
                        contract          = contract,
                        entry_price       = entry,
                        entry_snapshot    = state.get("Entry Snapshot", {}),
                        strategy          = state.get("Strategy", ""),
                        lots              = _wd_lots,
                        lot_size          = _wd_lot_size,
                        opposite_contract = opp,
                        # v96c FIX: Watchdog-restarted bots always lost authority_mode
                        # because it wasn't passed here. Now reads from the module-level
                        # flag so the global setting survives guardian restart.
                        authority_mode    = getattr(
                            __import__("api_helper"), "_GLOBAL_AUTHORITY_MODE", False),
                    )
                    if started:
                        self.restart_count += 1
                        # v79: enriched with the trade details that were
                        # previously missing — entry, lots/lot size, status,
                        # and exit info if the saved state already shows it
                        # closed (helps tell "legitimately needs a restart"
                        # apart from "this already exited, why is it back").
                        _wd_status = state.get("Status", "?")
                        _wd_exit_p = state.get("Exit Price", "")
                        _wd_detail = (
                            f"entry=₹{entry:.2f}, qty={_wd_lots}x{_wd_lot_size}={_wd_lots*_wd_lot_size}, "
                            f"status={_wd_status}"
                        )
                        if _wd_exit_p:
                            _wd_detail += f", exit=₹{_wd_exit_p}"
                        _log(f"[Watchdog] ♻ Restarted Guardian for {contract} "
                             f"({_wd_detail}, total restarts={self.restart_count})")
                        self._last_restarts.append({
                            "contract": contract,
                            "ts":       _dt.now().strftime("%H:%M:%S"),
                            "entry":    entry,
                        })
                except Exception as _re:
                    _log(f"[Watchdog] Restart failed for {contract}: {_re}")


class GuardianManager:
    """
    Manages the pool of Trade Guardian Bots.
    One manager per Streamlit session (stored in session_state).
    Thread-safe.
    """

    MAX_QUEUE_SIZE = 200

    def __init__(self):
        self._guardians: Dict[str, TradeGuardianBot] = {}
        self._lock      = threading.Lock()
        self._action_q  = queue.Queue(maxsize=self.MAX_QUEUE_SIZE)
        # Start the watchdog immediately — it monitors all guardians
        self._watchdog  = _GuardianWatchdog(self)
        self._watchdog.start()

    # ── Watchdog status ──────────────────────────────────────────────────────

    @property
    def watchdog_running(self) -> bool:
        return self._watchdog.is_alive()

    @property
    def watchdog_restarts(self) -> int:
        return self._watchdog.restart_count

    # ── Bot lifecycle ────────────────────────────────────────────────────────

    def start_guardian(self, contract: str, entry_price: float,
                        entry_snapshot: dict, strategy: str,
                        lots: int = 1, lot_size: int = 65,
                        opposite_contract: str = "",
                        target_price: float = 0.0,
                        partial_booking_enabled: bool = False,
                        partial_booking_pct: int = 50,
                        authority_mode: bool = True,
                        trail_enabled: bool = True,
                        trail_trigger_pct: float = 0.60,
                        trail_extension_step_pct: float = 0.60,
                        trail_sl_lock_pct: float = 0.50) -> bool:
        """Start a guardian for `contract`. Returns True if newly started."""
        with self._lock:
            if contract in self._guardians and self._guardians[contract].is_alive():
                return False   # already running
            bot = TradeGuardianBot(
                contract, entry_price, entry_snapshot, strategy,
                self._action_q, lots, lot_size, opposite_contract
            )
            # Configure partial profit booking settings
            bot.partial_booking_enabled = partial_booking_enabled
            bot.partial_booking_pct     = partial_booking_pct
            bot.target1_price           = target_price
            bot.original_lots           = lots
            # Trailing target / trailing SL — see _check_target_trail() for
            # the full mechanism. Defaults match TradeGuardianBot.__init__;
            # exposed here so a future caller can tune per-trade without
            # touching trade_guardian.py.
            bot.trail_enabled            = trail_enabled
            bot.TRAIL_TRIGGER_PCT        = trail_trigger_pct
            bot.TRAIL_EXTENSION_STEP_PCT = trail_extension_step_pct
            bot.TRAIL_SL_LOCK_PCT        = trail_sl_lock_pct
            # v84: every new Guardian now starts with whatever the global
            # Authority Mode toggle in the sidebar is set to, instead of
            # always defaulting to False. The per-alert toggle in each TPC
            # card can still override this individually after the fact.
            bot.authority_mode          = authority_mode
            if partial_booking_enabled and target_price > 0:
                _log(f"[Guardian:{contract}] Partial booking: "
                     f"{partial_booking_pct}% exit at Target 1 ₹{target_price:.2f}")
            bot.start()
            self._guardians[contract] = bot
            return True

    def stop_guardian(self, contract: str):
        """Stop and remove the guardian for `contract`."""
        with self._lock:
            bot = self._guardians.pop(contract, None)
        if bot:
            bot.stop()

    def stop_all(self):
        with self._lock:
            bots = list(self._guardians.values())
            self._guardians.clear()
        for bot in bots:
            bot.stop()

    # ── Action queue ─────────────────────────────────────────────────────────

    def get_pending_actions(self) -> List[GuardianAction]:
        """Drain the action queue (call this on every Streamlit render)."""
        actions = []
        while True:
            try:
                actions.append(self._action_q.get_nowait())
            except queue.Empty:
                break
        return actions

    # ── Status ───────────────────────────────────────────────────────────────

    def get_all_status(self) -> Dict[str, dict]:
        with self._lock:
            contracts = list(self._guardians.keys())
        return {c: self._guardians[c].get_status()
                for c in contracts if c in self._guardians}

    def get_guardian_status(self, contract: str) -> Optional[dict]:
        with self._lock:
            bot = self._guardians.get(contract)
        return bot.get_status() if bot else None

    @property
    def active_count(self) -> int:
        with self._lock:
            return sum(1 for b in self._guardians.values() if b.is_alive())

    def get_health_history(self, contract: str, last_n: int = 20) -> List[HealthSnapshot]:
        with self._lock:
            bot = self._guardians.get(contract)
        return bot.health_history[-last_n:] if bot else []


# Module-level singleton (shared across all imports in the same process)
_manager: Optional[GuardianManager] = None
_manager_lock = threading.Lock()

def get_or_create_manager() -> GuardianManager:
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = GuardianManager()
    return _manager
