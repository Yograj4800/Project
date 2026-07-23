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
import math
from datetime import datetime, timedelta
from dataclasses import dataclass, field
from typing import Optional, Dict, List, Any

from authority_engine import (
    AuthorityAction,
    GlobalAuthorityConfig,
    GlobalAuthorityMode,
    GlobalAuthorityState,
    IndividualAuthorityDecision,
    IndividualAuthorityMode,
    MetricValidity,
    TradeGuardianAnalysis,
    build_portfolio_risk_snapshot,
    build_system_risk_snapshot,
    compute_trade_risk_score,
    decide_global_authority,
    get_strategy_authority_profile,
    legacy_global_bool,
    migrate_legacy_individual_mode,
    normalize_global_mode,
    normalize_individual_mode,
    rank_trade_risk,
    resolve_effective_individual_mode,
    utcnow_iso,
)
from desktop_logging import configure_logging, get_logger
from desktop_runtime import record_authority_mode_apply, shutdown_requested
from runtime_paths import DB_PATH

# ── Module-level logger ─────────────────────────────────────────────────────
# Needed by _GuardianWatchdog and any other module-level code.
# Writes to the same daily log file as dashboard.py.

def _log(msg: str) -> None:
    """Write to console and daily log file."""
    configure_logging()
    get_logger("guardian").info(msg)


def _log_metric_degraded(*, contract: str, metric: str, reason: str, fallback_value, error: Exception | str) -> None:
    error_name = error if isinstance(error, str) else type(error).__name__
    _log(
        f"[GuardianMetricDegraded] contract={contract} metric={metric} reason={reason} "
        f"fallback_value={fallback_value} valid=false error={error_name}"
    )


def _analysis_degraded_metrics(analysis: TradeGuardianAnalysis | dict | None) -> list[str]:
    if analysis is None:
        return []
    payload = analysis.to_dict() if hasattr(analysis, "to_dict") else dict(analysis) if isinstance(analysis, dict) else {}
    critical = {
        "health": payload.get("health_score"),
        "survival": payload.get("survival_score"),
        "battlefield": payload.get("battlefield_advantage"),
        "decay": payload.get("decay_score"),
        "pe_threat": payload.get("pe_threat"),
        "thesis": payload.get("thesis_integrity"),
    }
    degraded = []
    for name, metric in critical.items():
        if isinstance(metric, dict) and not bool(metric.get("valid", False)):
            degraded.append(name)
    return degraded


def _derive_guardian_operational_health(
    *,
    running: bool,
    price_stale: bool,
    price_age_sec: Optional[float],
    last_check_age_sec: Optional[float],
    last_analysis_age_sec: Optional[float],
    last_authority_eval_age_sec: Optional[float],
    queue_size: int,
    queue_capacity: int,
    control_ack_status: str,
    risk_engine_healthy: bool = True,
    degraded_metrics: Optional[list[str]] = None,
) -> dict:
    degraded_metrics = list(degraded_metrics or [])
    price_fresh = bool(
        running
        and not price_stale
        and price_age_sec is not None
        and float(price_age_sec) <= 5.0
    )
    analysis_fresh = bool(
        running
        and last_check_age_sec is not None
        and last_analysis_age_sec is not None
        and float(last_check_age_sec) <= 4.0
        and float(last_analysis_age_sec) <= 4.0
    )
    authority_fresh = bool(
        running
        and last_authority_eval_age_sec is not None
        and float(last_authority_eval_age_sec) <= 10.0
    )
    queue_usage = (float(queue_size) / float(queue_capacity)) if queue_capacity > 0 else 0.0
    action_pipeline_healthy = bool(queue_usage < 0.80)
    control_ack_healthy = str(control_ack_status or "IDLE").upper() not in {"FAILED", "PENDING"}
    if not running:
        status = "STOPPED"
    elif price_fresh and analysis_fresh and action_pipeline_healthy and control_ack_healthy and risk_engine_healthy:
        status = "ACTIVE"
    elif price_age_sec is not None and float(price_age_sec) >= 20.0:
        status = "STALE"
    else:
        status = "DEGRADED"
    return {
        "status": status,
        "thread_alive": bool(running),
        "GUARDIAN_THREAD_ALIVE": bool(running),
        "GUARDIAN_PRICE_FRESH": price_fresh,
        "GUARDIAN_ANALYSIS_FRESH": analysis_fresh,
        "GUARDIAN_ACTION_PIPELINE_HEALTHY": action_pipeline_healthy,
        "GUARDIAN_CONTROL_ACK_HEALTHY": control_ack_healthy,
        "RISK_ENGINE_HEALTHY": bool(risk_engine_healthy),
        "RISK_ENGINE_DEGRADED": not bool(risk_engine_healthy),
        "DEGRADED_METRICS": degraded_metrics,
        "UI_STATE_FRESH": None,
        "price_age_sec": price_age_sec,
        "last_check_age_sec": last_check_age_sec,
        "last_analysis_age_sec": last_analysis_age_sec,
        "last_authority_eval_age_sec": last_authority_eval_age_sec,
        "action_queue_usage_pct": round(queue_usage * 100.0, 1),
        "control_ack_status": str(control_ack_status or "IDLE").upper(),
    }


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
    advantage:   Optional[int]
    battlefield_valid: bool
    action:      str
    reason:      str
    new_sl:      Optional[float] = None
    charges_breakeven: float = 0.0
    # Early Decay Detector fields
    decay_score:  int   = 0
    decay_label:  str   = "Healthy"
    decay_exit:   bool  = False
    authority_state: str = "MONITORING"
    guardian_check_count: int = 0
    price_source: str = "UNKNOWN"
    price_age_ms: int = 0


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
    health_degraded: bool = False


# ── Market Battlefield Engine ───────────────────────────────────────────────

def calculate_market_battlefield(ce_df, pe_df) -> dict:
    """
    Measures the Bull Army vs Bear Army strength in real-time.

    Bull Army  = CE OI + CE Delta + CE Gamma + CE Volume
    Bear Army  = PE OI + PE Delta + PE Gamma + PE Volume

    Advantage = Bull - Bear

    When Advantage shrinks rapidly, the guardian alerts BEFORE price reverses.
    """
    empty = {
        "bull_army": 50,
        "bear_army": 50,
        "advantage": None,
        "valid": False,
        "reason": "insufficient_data",
        "summary": "Battlefield: insufficient data",
    }
    if ce_df is None or pe_df is None:
        return empty
    if len(ce_df) < 14 or len(pe_df) < 14:
        return {**empty, "reason": "warmup_lt_14"}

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
            "valid": True,
            "reason": "ok",
            "verdict":    verdict,
            "summary": (
                f"Bull Army {bull_army} vs Bear Army {bear_army} | "
                f"Advantage {advantage:+d} ({verdict})"
            ),
        }
    except Exception as e:
        return {
            **empty,
            "reason": f"error:{type(e).__name__}",
            "summary": f"Battlefield error: {e}",
        }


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
        self._price_age_sec: float | None = None
        self._last_price: float = 0.0
        self._last_price_ts = None
        self._last_fresh_price_ts = None
        self._consecutive_stale_checks: int = 0
        self._last_price_resolved_at: float = 0.0
        self._last_check_started_ts: float = 0.0
        self._last_check_completed_ts: float = 0.0
        self._last_analysis_completed_ts: float = 0.0
        self._last_action_enqueued_ts: float = 0.0
        self._last_failover_state: dict[str, Any] = {}
        self._last_control_ack: dict[str, Any] = {
            "request_id": "",
            "scope": "",
            "requested_mode": "",
            "ack_status": "IDLE",
            "reason": "",
            "requested_at": None,
            "applied_at": None,
        }
        self._price_log_state: dict = {"source": None, "stale": None, "ts": 0.0}
        self._health_engine_degraded = False

        # Notification state
        self._last_health        = 100
        self._last_pe_threat     = 50
        self._entry_notified     = False
        self._entry_factors_snap: dict = {}   # set by caller for Thesis Integrity

        # Guardian Authority Mode — when True, guardian EXECUTES exits directly
        # instead of just pushing to the action queue.
        # Trigger thresholds (per reviewer's "Guardian Authority Mode"):
        self.authority_mode       = False   # set to True in dashboard to enable
        self.auth_health_thresh   = 40      # exit if health drops below this
        self.auth_pe_thresh       = 70      # exit if PE threat exceeds this
        self.auth_thesis_thresh   = 50      # exit if thesis integrity drops below this
        self.auth_advantage_thresh= 10      # exit if battlefield advantage drops below this
        self.auth_entry_grace_sec = 150
        self.auth_confirm_checks  = 3
        self.auth_emergency_health_thresh = 25
        self.auth_emergency_pe_thresh = 90
        self.auth_profit_lock_min_pct = 10.0
        self.auth_profit_drawdown_pct = 4.0
        self._authority_state = "ENTRY_GRACE"
        self._authority_state_last_logged = ""
        self._authority_last_log_ts = 0.0
        self._battlefield_state_last_logged = ""
        self._battlefield_last_log_ts = 0.0
        self._authority_bad_counts = {
            "health": 0,
            "advantage": 0,
            "pe_threat": 0,
            "decay": 0,
            "thesis": 0,
        }
        self._entry_decay_score: Optional[int] = None
        self._entry_trend_energy = self.entry_snapshot.get("Trend Energy")
        self._entry_momentum_state = self.entry_snapshot.get("Momentum")
        self._entry_health = self.entry_snapshot.get("Health Score")
        self._entry_survival = self.entry_snapshot.get("Survival Score")
        self._entry_battlefield_advantage = self.entry_snapshot.get("Battlefield Advantage")
        self._entry_pe_threat = self.entry_snapshot.get("PE Threat")
        self._entry_thesis_state = self.entry_snapshot.get("Thesis Integrity")
        self._max_price_since_entry = float(entry_price)
        self._max_pnl_pct = 0.0
        self._drawdown_from_peak_pct = 0.0
        self._time_in_profit_sec = 0.0
        self._time_below_entry_sec = 0.0
        self.authority_profile = get_strategy_authority_profile(strategy)
        self.configured_authority_mode = IndividualAuthorityMode.ADVISORY.value
        self.manual_authority_override: Optional[str] = None
        self.effective_authority_mode = IndividualAuthorityMode.ADVISORY.value
        self.global_authority_mode = GlobalAuthorityMode.SELECTIVE.value
        self.global_authority_state = GlobalAuthorityState.NORMAL.value
        self.authority_shadow_mode = False
        self._authority_last_eval_ts = 0.0
        self._authority_next_eval_ts = 0.0
        self._authority_confirmation_observation_count = 0
        self._authority_restore_status = "NATIVE"
        self._authority_restore_reason = ""
        self._authority_bad_since: Dict[str, Optional[float]] = {
            "health": None,
            "advantage": None,
            "pe_threat": None,
            "decay": None,
            "thesis": None,
        }
        self._last_analysis: Optional[TradeGuardianAnalysis] = None
        self._last_individual_decision: Optional[IndividualAuthorityDecision] = None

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

    def set_authority_configuration(
        self,
        *,
        configured_mode: Any = None,
        manual_override: Any = None,
        global_mode: Any = None,
        global_state: Any = None,
        shadow_mode: Optional[bool] = None,
        legacy_bool: Optional[bool] = None,
    ) -> None:
        if configured_mode is not None:
            self.configured_authority_mode = normalize_individual_mode(configured_mode)
        if manual_override is not None:
            normalized = normalize_individual_mode(manual_override)
            self.manual_authority_override = None if normalized == IndividualAuthorityMode.INHERIT_GLOBAL.value else normalized
        if global_mode is not None:
            self.global_authority_mode = normalize_global_mode(global_mode)
        if global_state is not None:
            self.global_authority_state = str(global_state or GlobalAuthorityState.NORMAL.value).upper()
        if shadow_mode is not None:
            self.authority_shadow_mode = bool(shadow_mode)
        if legacy_bool is not None:
            if bool(legacy_bool):
                self.configured_authority_mode = IndividualAuthorityMode.FULL_AUTHORITY.value
            elif self.configured_authority_mode == IndividualAuthorityMode.FULL_AUTHORITY.value:
                self.configured_authority_mode = IndividualAuthorityMode.ADVISORY.value

        self.effective_authority_mode = resolve_effective_individual_mode(
            configured_mode=self.configured_authority_mode,
            global_mode=self.global_authority_mode,
            manual_override=self.manual_authority_override,
            profile=self.authority_profile,
            legacy_authority_bool=legacy_bool,
            emergency_state=self.global_authority_state in {
                GlobalAuthorityState.LOCKDOWN.value,
                GlobalAuthorityState.RECOVERY.value,
            },
        )
        self.authority_mode = self.effective_authority_mode in {
            IndividualAuthorityMode.PROTECTION_ONLY.value,
            IndividualAuthorityMode.FULL_AUTHORITY.value,
        }

    def apply_authority_mode_request(
        self,
        *,
        request_id: str,
        scope: str,
        requested_mode: str,
        requested_at: str,
        trade_id: str = "",
        configured_mode: Any = None,
        manual_override: Any = None,
        global_mode: Any = None,
        global_state: Any = None,
        shadow_mode: Optional[bool] = None,
        legacy_bool: Optional[bool] = None,
    ) -> dict:
        self.set_authority_configuration(
            configured_mode=configured_mode,
            manual_override=manual_override,
            global_mode=global_mode,
            global_state=global_state,
            shadow_mode=shadow_mode,
            legacy_bool=legacy_bool,
        )
        applied_at = datetime.now().isoformat(timespec="seconds")
        ack = {
            "request_id": str(request_id or ""),
            "scope": str(scope or "").upper(),
            "trade_id": str(trade_id or self.contract),
            "requested_mode": str(requested_mode or ""),
            "configured_mode": str(self.configured_authority_mode or ""),
            "effective_mode": str(self.effective_authority_mode or ""),
            "guardian_id": str(self.contract),
            "requested_at": str(requested_at or ""),
            "applied_at": applied_at,
            "ack_status": "APPLIED",
            "success": True,
            "reason": "guardian_applied",
        }
        self._last_control_ack = dict(ack)
        _log(
            f"[AuthorityModeApplied] request_id={ack['request_id']} guardian_id={self.contract} "
            f"configured_mode={ack['configured_mode']} effective_mode={ack['effective_mode']} "
            f"applied_at={applied_at} success=true reason={ack['reason']}"
        )
        return ack

    def _mark_action_enqueued(self, action_name: str) -> None:
        self._last_action_enqueued_ts = time.time()
        try:
            queue_size = int(self.action_queue.qsize()) if self.action_queue is not None else 0
        except Exception:
            queue_size = -1
        _log(
            f"[GuardianActionQueue] contract={self.contract} action={action_name} "
            f"queue_size={queue_size} at={datetime.now().isoformat(timespec='seconds')}"
        )

    def export_authority_runtime_state(self) -> dict:
        analysis = self._last_analysis.to_dict() if hasattr(self._last_analysis, "to_dict") else (
            dict(self._last_analysis) if isinstance(self._last_analysis, dict) else None
        )
        decision = self._last_individual_decision.to_dict() if hasattr(self._last_individual_decision, "to_dict") else (
            dict(self._last_individual_decision) if isinstance(self._last_individual_decision, dict) else None
        )
        return {
            "contract": self.contract,
            "strategy": self.strategy,
            "created_at": self.created_at.isoformat(timespec="seconds"),
            "authority_state": self._authority_state,
            "authority_bad_counts": dict(self._authority_bad_counts),
            "authority_bad_since": dict(self._authority_bad_since),
            "entry_decay_score": self._entry_decay_score,
            "entry_trend_energy": self._entry_trend_energy,
            "entry_momentum_state": self._entry_momentum_state,
            "entry_health": self._entry_health,
            "entry_survival": self._entry_survival,
            "entry_battlefield_advantage": self._entry_battlefield_advantage,
            "entry_pe_threat": self._entry_pe_threat,
            "entry_thesis_state": self._entry_thesis_state,
            "max_price_since_entry": float(self._max_price_since_entry),
            "max_pnl_pct": float(self._max_pnl_pct),
            "drawdown_from_peak_pct": float(self._drawdown_from_peak_pct),
            "time_in_profit_sec": float(self._time_in_profit_sec),
            "time_below_entry_sec": float(self._time_below_entry_sec),
            "configured_authority_mode": self.configured_authority_mode,
            "manual_authority_override": self.manual_authority_override,
            "effective_authority_mode": self.effective_authority_mode,
            "global_authority_mode": self.global_authority_mode,
            "global_authority_state": self.global_authority_state,
            "authority_shadow_mode": bool(self.authority_shadow_mode),
            "authority_last_eval_ts": float(self._authority_last_eval_ts),
            "authority_next_eval_ts": float(self._authority_next_eval_ts),
            "authority_confirmation_observation_count": int(self._authority_confirmation_observation_count),
            "authority_restore_status": self._authority_restore_status,
            "authority_restore_reason": self._authority_restore_reason,
            "authority_profile": self.authority_profile.to_dict(),
            "last_analysis": analysis,
            "last_individual_decision": decision,
            "last_control_ack": dict(self._last_control_ack),
            "saved_at": datetime.now().isoformat(timespec="seconds"),
        }

    def restore_authority_runtime_state(self, state: Optional[dict]) -> None:
        if not isinstance(state, dict) or not state:
            return
        try:
            created_at = state.get("created_at")
            if created_at:
                self.created_at = datetime.fromisoformat(str(created_at))
        except Exception:
            pass
        self._authority_state = str(state.get("authority_state", self._authority_state) or self._authority_state)
        self._authority_bad_counts.update(
            {
                key: int((state.get("authority_bad_counts", {}) or {}).get(key, self._authority_bad_counts.get(key, 0)) or 0)
                for key in self._authority_bad_counts
            }
        )
        restored_bad_since = state.get("authority_bad_since", {}) or {}
        for key in self._authority_bad_since:
            ts = restored_bad_since.get(key)
            self._authority_bad_since[key] = float(ts) if ts not in (None, "") else None
        self._entry_decay_score = state.get("entry_decay_score", self._entry_decay_score)
        self._entry_trend_energy = state.get("entry_trend_energy", self._entry_trend_energy)
        self._entry_momentum_state = state.get("entry_momentum_state", self._entry_momentum_state)
        self._entry_health = state.get("entry_health", self._entry_health)
        self._entry_survival = state.get("entry_survival", self._entry_survival)
        self._entry_battlefield_advantage = state.get("entry_battlefield_advantage", self._entry_battlefield_advantage)
        self._entry_pe_threat = state.get("entry_pe_threat", self._entry_pe_threat)
        self._entry_thesis_state = state.get("entry_thesis_state", self._entry_thesis_state)
        self._max_price_since_entry = float(state.get("max_price_since_entry", self._max_price_since_entry) or self._max_price_since_entry)
        self._max_pnl_pct = float(state.get("max_pnl_pct", self._max_pnl_pct) or self._max_pnl_pct)
        self._drawdown_from_peak_pct = float(state.get("drawdown_from_peak_pct", self._drawdown_from_peak_pct) or self._drawdown_from_peak_pct)
        self._time_in_profit_sec = float(state.get("time_in_profit_sec", self._time_in_profit_sec) or self._time_in_profit_sec)
        self._time_below_entry_sec = float(state.get("time_below_entry_sec", self._time_below_entry_sec) or self._time_below_entry_sec)
        if isinstance(state.get("last_analysis"), dict):
            self._last_analysis = dict(state["last_analysis"])
        if isinstance(state.get("last_individual_decision"), dict):
            self._last_individual_decision = dict(state["last_individual_decision"])
        if isinstance(state.get("last_control_ack"), dict):
            self._last_control_ack = dict(state["last_control_ack"])
        if state.get("manual_authority_override") is not None:
            self.manual_authority_override = normalize_individual_mode(state.get("manual_authority_override"))
        if state.get("configured_authority_mode") is not None:
            self.configured_authority_mode = normalize_individual_mode(state.get("configured_authority_mode"), default=self.configured_authority_mode)
        if state.get("global_authority_mode") is not None:
            self.global_authority_mode = normalize_global_mode(state.get("global_authority_mode"), default=self.global_authority_mode)
        if state.get("global_authority_state") is not None:
            self.global_authority_state = str(state.get("global_authority_state") or self.global_authority_state).upper()
        if state.get("authority_shadow_mode") is not None:
            self.authority_shadow_mode = bool(state.get("authority_shadow_mode"))
        self._authority_last_eval_ts = float(state.get("authority_last_eval_ts", self._authority_last_eval_ts) or self._authority_last_eval_ts)
        self._authority_next_eval_ts = float(state.get("authority_next_eval_ts", self._authority_next_eval_ts) or self._authority_next_eval_ts)
        self._authority_confirmation_observation_count = int(
            state.get("authority_confirmation_observation_count", self._authority_confirmation_observation_count)
            or self._authority_confirmation_observation_count
        )
        self._authority_restore_status = str(state.get("authority_restore_status", self._authority_restore_status) or self._authority_restore_status)
        self._authority_restore_reason = str(state.get("authority_restore_reason", self._authority_restore_reason) or self._authority_restore_reason)
        if self._authority_last_eval_ts > 0 and self._authority_next_eval_ts <= 0:
            self._authority_next_eval_ts = self._authority_last_eval_ts + float(self.authority_profile.authority_eval_interval_sec)
        _log(
            f"[AuthorityRestore] trade_id={self.contract} state={self._authority_state} "
            f"runtime_sec={self.runtime_seconds:.1f} mfe={self._max_pnl_pct:.2f} "
            f"drawdown={self._drawdown_from_peak_pct:.2f} restore_status={self._authority_restore_status} "
            f"reason={self._authority_restore_reason or 'restored'}"
        )

    def get_status(self) -> dict:
        snap = self.last_snapshot
        analysis = self._last_analysis.to_dict() if hasattr(self._last_analysis, "to_dict") else (
            dict(self._last_analysis) if isinstance(self._last_analysis, dict) else None
        )
        decision = self._last_individual_decision.to_dict() if hasattr(self._last_individual_decision, "to_dict") else (
            dict(self._last_individual_decision) if isinstance(self._last_individual_decision, dict) else None
        )
        risk_score = compute_trade_risk_score(self._last_analysis) if (self._last_analysis and not isinstance(self._last_analysis, dict)) else 0
        now_ts = time.time()
        last_check_age_sec = (now_ts - self._last_check_completed_ts) if self._last_check_completed_ts > 0 else None
        last_analysis_age_sec = (now_ts - self._last_analysis_completed_ts) if self._last_analysis_completed_ts > 0 else None
        last_authority_eval_age_sec = (now_ts - self._authority_last_eval_ts) if self._authority_last_eval_ts > 0 else None
        queue_capacity = int(getattr(self.action_queue, "maxsize", 0) or 0)
        try:
            queue_size = int(self.action_queue.qsize()) if self.action_queue is not None else 0
        except Exception:
            queue_size = 0
        degraded_metrics = _analysis_degraded_metrics(self._last_analysis)
        risk_engine_healthy = len(degraded_metrics) == 0
        operational_health = _derive_guardian_operational_health(
            running=self.is_alive() and not self.is_stopped,
            price_stale=bool(self._price_stale),
            price_age_sec=self._price_age_sec,
            last_check_age_sec=last_check_age_sec,
            last_analysis_age_sec=last_analysis_age_sec,
            last_authority_eval_age_sec=last_authority_eval_age_sec,
            queue_size=queue_size,
            queue_capacity=queue_capacity,
            control_ack_status=str(self._last_control_ack.get("ack_status", "IDLE") or "IDLE"),
            risk_engine_healthy=risk_engine_healthy,
            degraded_metrics=degraded_metrics,
        )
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
            "advantage":    snap.advantage    if snap and snap.advantage is not None else None,
            "battlefield_valid": snap.battlefield_valid if snap else False,
            "action":       snap.action       if snap else "HOLD",
            "live_price":   snap.live_price   if snap else self.entry_price,
            "pnl_pct":      snap.pnl_pct      if snap else 0.0,
            "charges_be":   self._charges["breakeven_price"],
            "history_count": len(self.health_history),
            "decay_score":  snap.decay_score  if snap else 0,
            "decay_label":  snap.decay_label  if snap else "Healthy",
            "decay_exit":   snap.decay_exit   if snap else False,
            "authority_state": snap.authority_state if snap else self._authority_state,
            "configured_authority_mode": self.configured_authority_mode,
            "manual_authority_override": self.manual_authority_override,
            "effective_authority_mode": self.effective_authority_mode,
            "global_authority_mode": self.global_authority_mode,
            "global_authority_state": self.global_authority_state,
            "authority_shadow_mode": bool(self.authority_shadow_mode),
            "last_authority_eval_at": float(self._authority_last_eval_ts),
            "next_authority_eval_at": float(self._authority_next_eval_ts),
            "confirmation_observation_count": int(self._authority_confirmation_observation_count),
            "authority_restore_status": self._authority_restore_status,
            "authority_restore_reason": self._authority_restore_reason,
            "authority_profile": self.authority_profile.to_dict(),
            "authority_risk_score": risk_score,
            "analysis": analysis,
            "individual_authority_decision": decision,
            "price_source": self._price_source,
            "price_age_sec": self._price_age_sec,
            "price_stale": bool(self._price_stale),
            "last_price_tick_at": self._last_price_ts.isoformat(timespec="seconds") if isinstance(self._last_price_ts, datetime) else None,
            "last_price_resolved_at": datetime.fromtimestamp(self._last_price_resolved_at).isoformat(timespec="seconds") if self._last_price_resolved_at > 0 else None,
            "last_fresh_price_at": self._last_fresh_price_ts.isoformat(timespec="seconds") if isinstance(self._last_fresh_price_ts, datetime) else None,
            "last_guardian_check_at": datetime.fromtimestamp(self._last_check_completed_ts).isoformat(timespec="seconds") if self._last_check_completed_ts > 0 else None,
            "last_guardian_check_age_sec": last_check_age_sec,
            "last_analysis_at": datetime.fromtimestamp(self._last_analysis_completed_ts).isoformat(timespec="seconds") if self._last_analysis_completed_ts > 0 else None,
            "last_analysis_age_sec": last_analysis_age_sec,
            "last_authority_eval_age_sec": last_authority_eval_age_sec,
            "last_action_enqueued_at": datetime.fromtimestamp(self._last_action_enqueued_ts).isoformat(timespec="seconds") if self._last_action_enqueued_ts > 0 else None,
            "last_control_ack": dict(self._last_control_ack),
            "health_valid": bool(((analysis or {}).get("health_score", {}) or {}).get("valid", False)) if isinstance(analysis, dict) else False,
            "survival_valid": bool(((analysis or {}).get("survival_score", {}) or {}).get("valid", False)) if isinstance(analysis, dict) else False,
            "risk_engine_degraded": not risk_engine_healthy,
            "degraded_metrics": degraded_metrics,
            "operational_health": operational_health,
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
        self._last_check_started_ts = time.time()
        self.check_count += 1

        # ── Get live price ─────────────────────────────────────────────────
        live_price = self._get_live_price()
        if not live_price or live_price <= 0:
            self._last_check_completed_ts = time.time()
            return
        pnl_pct = (live_price - self.entry_price) / self.entry_price * 100

        # ── Get candle data ────────────────────────────────────────────────
        df = self._get_df(self.contract)
        if df is None or df.empty:
            self._last_check_completed_ts = time.time()
            return

        opp_df = self._get_df(self.opposite_contract) if self.opposite_contract else None

        # ── Compute charges-aware break-even ──────────────────────────────
        ch = calculate_fo_charges(self.entry_price, live_price,
                                   self.lots, self.lot_size)
        be_price = ch["breakeven_price"]

        # ── Health engines ─────────────────────────────────────────────────
        # v97 FIX: If any health engine throws, do not silently fall back to
        # calm/comfortable scores. Unknown health must lean cautious so the
        # survival engine cannot mistake an engine failure for a healthy trade.
        self._health_engine_degraded = False
        health      = 35
        rev_prob    = 55
        te_energy   = 40
        gamma_px    = 40
        pe_threat   = 60
        bull_army   = 40
        bear_army   = 60
        advantage   = -10
        health_valid = False
        health_reason = "not_evaluated"
        survival_valid = False
        survival_reason = "not_evaluated"
        battlefield_valid = False
        battlefield_reason = "not_evaluated"
        decay_valid = False
        decay_reason = "not_evaluated"
        thesis_valid = False
        thesis_reason = "not_evaluated"
        trend_energy_valid = False
        trend_energy_reason = "not_evaluated"
        reversal_probability_valid = False
        reversal_probability_reason = "not_evaluated"
        pe_threat_valid = False
        pe_threat_reason = "calculate_market_battlefield_unavailable"
        battlefield = {"valid": False, "reason": battlefield_reason}

        if not self.entry_snapshot:
            health_reason = "entry_snapshot_missing"
            reversal_probability_reason = "entry_snapshot_missing"

        try:
            from market_intelligence import calculate_trend_energy
            te = calculate_trend_energy(df)
            te_energy = te.get("energy", te_energy)
            trend_energy_valid = True
            trend_energy_reason = "ok"
        except Exception as _exc_342_te:
            _log(f"[Guardian] _exc_342: {_exc_342_te} | ) health   = hr.get(health,   70) rev_")
            self._health_engine_degraded = True
            trend_energy_valid = False
            trend_energy_reason = f"calculate_trend_energy_exception:{type(_exc_342_te).__name__}"
            _log_metric_degraded(
                contract=self.contract,
                metric="trend_energy",
                reason="calculate_trend_energy_exception",
                fallback_value=te_energy,
                error=_exc_342_te,
            )

        try:
            from market_intelligence import calculate_alert_health
            if self.entry_snapshot:
                hr = calculate_alert_health(
                    self.entry_snapshot, df.tail(30),
                    trade_type="BUY", live_price=live_price
                )
                health = hr.get("health", health)
                rev_prob = max(0, 100 - health)
                health_valid = True
                health_reason = "ok"
                reversal_probability_valid = True
                reversal_probability_reason = "derived_from_health"
        except Exception as _exc_342_health:
            _log(f"[Guardian] _exc_342: {_exc_342_health} | ) health   = hr.get(health,   70) rev_")
            self._health_engine_degraded = True
            health_valid = False
            health_reason = f"calculate_alert_health_exception:{type(_exc_342_health).__name__}"
            reversal_probability_valid = False
            reversal_probability_reason = health_reason
            _log_metric_degraded(
                contract=self.contract,
                metric="health",
                reason="calculate_alert_health_exception",
                fallback_value=health,
                error=_exc_342_health,
            )
            _log_metric_degraded(
                contract=self.contract,
                metric="reversal_probability",
                reason="calculate_alert_health_exception",
                fallback_value=rev_prob,
                error=_exc_342_health,
            )

        try:
            battlefield = calculate_market_battlefield(df, opp_df)
            bull_army   = battlefield["bull_army"]
            bear_army   = battlefield["bear_army"]
            advantage   = battlefield["advantage"]
            pe_threat   = bear_army
            battlefield_valid = bool(battlefield.get("valid", False))
            battlefield_reason = str(battlefield.get("reason", "ok"))
            pe_threat_valid = battlefield_valid and not self._price_stale
            pe_threat_reason = "ok" if pe_threat_valid else ("price_stale" if self._price_stale else battlefield_reason)
        except Exception as _exc_351:
            _log(f"[Guardian] _exc_351: {_exc_351} | bear_army   = battlefield[bear_army] a")
            self._health_engine_degraded = True
            battlefield_valid = False
            battlefield_reason = f"calculate_market_battlefield_exception:{type(_exc_351).__name__}"
            pe_threat_valid = False
            pe_threat_reason = battlefield_reason
            battlefield = {"valid": False, "reason": battlefield_reason}
            _log_metric_degraded(
                contract=self.contract,
                metric="battlefield",
                reason="calculate_market_battlefield_exception",
                fallback_value=advantage,
                error=_exc_351,
            )
            _log_metric_degraded(
                contract=self.contract,
                metric="pe_threat",
                reason="calculate_market_battlefield_exception",
                fallback_value=pe_threat,
                error=_exc_351,
            )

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
            decay_valid = True
            decay_reason = "ok"
        except Exception as _exc_366:
            _log(f"[Guardian] _exc_366: {_exc_366} | decay_score = decay_res.get(decay_score")
            self._health_engine_degraded = True
            decay_valid = False
            decay_reason = f"calculate_momentum_decay_exception:{type(_exc_366).__name__}"
            _log_metric_degraded(
                contract=self.contract,
                metric="decay",
                reason="calculate_momentum_decay_exception",
                fallback_value=decay_score,
                error=_exc_366,
            )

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
                        health_degraded = self._health_engine_degraded,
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
            survival_valid = True
            survival_reason = "ok"
            mfe_pct  = max(float(self._max_pnl_pct or 0.0), float(pnl_pct))
            if action == "TRAIL_SL":
                suppress_reason = None
                if self._authority_state == "ENTRY_GRACE" and mfe_pct < 8.0:
                    suppress_reason = f"entry_grace_blocked mfe={mfe_pct:.2f}%<8.00%"
                elif mfe_pct < 3.0:
                    suppress_reason = f"tiny_profit_noise mfe={mfe_pct:.2f}%<3.00%"
                elif mfe_pct < 7.0 and self._authority_state not in {
                    "DETERIORATION_CONFIRMING",
                    "PROFIT_PROTECTION",
                    "EMERGENCY_EXIT",
                }:
                    suppress_reason = (
                        f"monitoring_trail_deferred mfe={mfe_pct:.2f}%<7.00% state={self._authority_state}"
                    )
                if suppress_reason:
                    _log(
                        f"[SLMutation] contract={self.contract} strategy={self.strategy} "
                        f"authority_state={self._authority_state} runtime_sec={self.runtime_seconds:.1f} "
                        f"entry={self.entry_price:.2f} current_price={live_price:.2f} pnl_pct={pnl_pct:.2f} "
                        f"mfe_pct={mfe_pct:.2f} old_sl={self.current_sl:.2f} new_sl={new_sl or 0.0:.2f} "
                        f"survival={float(survival):.1f} action_source=SURVIVAL_ENGINE_SUPPRESSED reason={suppress_reason}"
                    )
                    action = "MONITOR"
                    reason = f"{reason} | trail suppressed: {suppress_reason}"
                    new_sl = None

            # Override: ensure new_sl is NEVER below charges break-even
            if new_sl and new_sl < be_price:
                new_sl = round(be_price * 1.002, 2)   # be_price + 0.2% buffer

        except Exception as exc:
            get_logger("guardian").exception(
                "Guardian survival evaluation failed for %s", self.contract
            )
            self._health_engine_degraded = True
            survival_valid = False
            survival_reason = f"evaluate_trade_survival_exception:{type(exc).__name__}"
            survival, action, reason, new_sl = 35, "MONITOR", f"RISK_ENGINE_DEGRADED: survival_eval_failed:{type(exc).__name__}", None
            _log_metric_degraded(
                contract=self.contract,
                metric="survival",
                reason="evaluate_trade_survival_exception",
                fallback_value=survival,
                error=exc,
            )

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
        if (health_valid and survival_valid and int(health) < 35 and pnl_pct < -15.0 and survival < 55
                and action not in ("EXIT_PROFIT","EXIT_EVEN","EXIT_LOSS","EXIT_THESIS","EXIT_DECAY")):
            action = "EXIT_LOSS"
            reason = (f"⚠️ Emergency rule: Health {int(health)}/100 + P&L {pnl_pct:.1f}% "
                      f"+ Survival {survival:.0f}/100 — triple deterioration. "
                      f"Exit now before hitting hard SL.")
            _log(f"[Guardian] Emergency exit triggered: health={health:.0f} "
                 f"pnl={pnl_pct:.1f}% survival={survival:.0f}")

        # ── Record snapshot ────────────────────────────────────────────────
        if self._entry_decay_score is None:
            self._entry_decay_score = int(decay_score)
        self._update_profit_tracking(live_price, pnl_pct)
        self._log_battlefield_state(
            battlefield_valid,
            advantage if battlefield_valid else None,
            str(battlefield.get("reason", "unknown")),
        )
        _authority_survival = float(survival) if survival_valid else 100.0
        self._authority_state = self._determine_authority_state(
            health=int(health),
            health_valid=health_valid,
            survival=_authority_survival,
            survival_valid=survival_valid,
            pe_threat=int(pe_threat),
            pe_threat_valid=pe_threat_valid,
            advantage=advantage if battlefield_valid else None,
            battlefield_valid=battlefield_valid,
            thesis_exit=False,
            thesis_valid=thesis_valid,
            decay_score=int(decay_score),
            decay_exit=bool(decay_exit),
            decay_valid=decay_valid,
            pnl_pct=float(pnl_pct),
            live_price=float(live_price),
        )
        snap = HealthSnapshot(
            timestamp=datetime.now(),
            live_price=live_price,
            pnl_pct=round(pnl_pct, 2),
            health=int(health),
            survival=round(survival, 1),
            pe_threat=int(pe_threat),
            bull_army=int(bull_army),
            bear_army=int(bear_army),
            advantage=int(advantage) if battlefield_valid and advantage is not None else None,
            battlefield_valid=battlefield_valid,
            action=action,
            reason=reason,
            new_sl=new_sl,
            charges_breakeven=be_price,
            decay_score=int(decay_score),
            decay_label=decay_label,
            decay_exit=decay_exit,
            authority_state=self._authority_state,
            guardian_check_count=self.check_count,
            price_source=self._price_source,
            price_age_ms=0 if self._price_age_sec is None else int(float(self._price_age_sec) * 1000),
        )
        self.health_history.append(snap)
        if len(self.health_history) > self.MAX_HISTORY:
            self.health_history = self.health_history[-self.MAX_HISTORY:]
        self.last_snapshot = snap
        self._last_analysis_completed_ts = time.time()

        # ── Partial Profit Booking check ───────────────────────────────────
        # Runs BEFORE SL update so we can catch the target hit cleanly.
        # If partial fires, skip to next cycle (don't also trigger full exit).
        if self._check_partial_booking(live_price):
            self._last_check_completed_ts = time.time()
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
            self._log_sl_mutation(
                old_sl=_old_sl,
                new_sl=new_sl,
                current_price=live_price,
                pnl_pct=pnl_pct,
                survival=float(survival),
                action_source="SURVIVAL_ENGINE",
                reason=str(reason),
            )
            self._log_sl_state(source="SURVIVAL_ENGINE")
            # Notify via Telegram when SL is trailed to protect profit
            if new_sl > self.entry_price:   # only notify when in profit
                try:
                    from notifications import get_notification_manager as _gnm
                    _gnm().notify_sl_trail(
                        contract=self.contract,
                        entry_price=self.entry_price,
                        live_price=live_price,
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
                thesis_valid = True
                thesis_reason = "ok"
                if thesis["should_exit"] and thesis["integrity_pct"] < 60:
                    thesis_exit = True
                    thesis_reason = "thesis_exit"
                    try:
                        ga_thesis = GuardianAction(
                            contract=self.contract, action="EXIT_THESIS",
                            survival=survival, live_price=live_price,
                            new_sl=None, reason=thesis["summary"],
                            timestamp=datetime.now(), urgency="CRITICAL",
                            health_degraded=self._health_engine_degraded,
                        )
                        self.action_queue.put_nowait(ga_thesis)
                    except queue.Full:
                        pass
            except Exception as _exc_487:
                self._health_engine_degraded = True
                thesis_valid = False
                thesis_reason = f"calculate_thesis_integrity_exception:{type(_exc_487).__name__}"
                _log_metric_degraded(
                    contract=self.contract,
                    metric="thesis",
                    reason="calculate_thesis_integrity_exception",
                    fallback_value=0.0 if thesis_exit else 100.0,
                    error=_exc_487,
                )
                _log(f"[Guardian] _exc_487: {_exc_487} | self.action_queue.put_nowait(ga_thesis) ")

        # ── Send notifications ─────────────────────────────────────────────
        analysis = self._build_guardian_analysis(
            live_price=float(live_price),
            pnl_pct=float(pnl_pct),
            health=int(health),
            health_valid=health_valid,
            health_reason=health_reason,
            survival=float(survival),
            survival_valid=survival_valid,
            survival_reason=survival_reason,
            pe_threat=int(pe_threat),
            pe_threat_valid=pe_threat_valid,
            pe_threat_reason=pe_threat_reason,
            bull_army=int(bull_army),
            bear_army=int(bear_army),
            advantage=advantage if battlefield_valid else None,
            battlefield_valid=battlefield_valid,
            battlefield_reason=str(battlefield.get("reason", "unknown")),
            decay_score=int(decay_score),
            decay_valid=decay_valid,
            decay_reason=decay_reason,
            decay_label=str(decay_label),
            decay_exit=bool(decay_exit),
            thesis_exit=bool(thesis_exit),
            thesis_valid=thesis_valid,
            thesis_reason=thesis_reason,
            trend_energy=int(te_energy),
            trend_energy_valid=trend_energy_valid,
            trend_energy_reason=trend_energy_reason,
            reversal_probability=int(rev_prob),
            reversal_probability_valid=reversal_probability_valid,
            reversal_probability_reason=reversal_probability_reason,
            action=str(action),
            reason=str(reason),
        )
        self._last_analysis = analysis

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
                    health_degraded = self._health_engine_degraded,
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
                health_degraded = self._health_engine_degraded,
            )
            try:
                self.action_queue.put_nowait(ga)
            except queue.Full:
                pass

        # ── Guardian Authority Mode — DIRECT EXECUTION ───────────────────
        # When authority_mode=True, guardian doesn't just recommend — it acts.
        # Triggers: Health < 40, PE Threat > 70, Thesis Integrity < 50%,
        #           Battlefield Advantage < 10.
        if not self._stop_event.is_set() and self._should_run_authority_evaluation(
            now_ts=time.time(),
            health=int(health),
            health_valid=health_valid,
            survival=_authority_survival,
            survival_valid=survival_valid,
            pe_threat=int(pe_threat),
            pe_threat_valid=pe_threat_valid,
            pnl_pct=float(pnl_pct),
        ):
            authority_decision = self._evaluate_authority_exit(
                analysis=analysis,
                health=int(health),
                health_valid=health_valid,
                survival=_authority_survival,
                survival_valid=survival_valid,
                pe_threat=int(pe_threat),
                pe_threat_valid=pe_threat_valid,
                advantage=advantage if battlefield_valid else None,
                battlefield_valid=battlefield_valid,
                thesis_exit=bool(thesis_exit),
                thesis_valid=thesis_valid,
                decay_score=int(decay_score),
                decay_label=str(decay_label),
                decay_exit=bool(decay_exit),
                decay_valid=decay_valid,
                pnl_pct=float(pnl_pct),
                live_price=float(live_price),
            )
            self._authority_last_eval_ts = time.time()
            self._authority_next_eval_ts = self._authority_last_eval_ts + float(self.authority_profile.authority_eval_interval_sec)
            self._authority_confirmation_observation_count += 1
            self._authority_state = self._determine_authority_state(
                health=int(health),
                health_valid=health_valid,
                survival=_authority_survival,
                survival_valid=survival_valid,
                pe_threat=int(pe_threat),
                pe_threat_valid=pe_threat_valid,
                advantage=advantage if battlefield_valid else None,
                battlefield_valid=battlefield_valid,
                thesis_exit=bool(thesis_exit),
                thesis_valid=thesis_valid,
                decay_score=int(decay_score),
                decay_exit=bool(decay_exit),
                decay_valid=decay_valid,
                pnl_pct=float(pnl_pct),
                live_price=float(live_price),
            )
            self._log_authority_state(
                health=int(health),
                survival=float(survival),
                pe_threat=int(pe_threat),
                advantage=advantage if battlefield_valid else None,
                battlefield_valid=battlefield_valid,
                decay_score=int(decay_score),
                decay_label=str(decay_label),
                pnl_pct=float(pnl_pct),
                decision=authority_decision,
            )
            self._last_individual_decision = IndividualAuthorityDecision(
                alert_id=self.contract,
                trade_id=self.contract,
                timestamp=utcnow_iso(),
                configured_mode=self.configured_authority_mode,
                effective_mode=self.effective_authority_mode,
                authority_state=self._authority_state,
                hold_runtime_sec=float(self.runtime_seconds),
                grace_remaining_sec=max(0.0, float(self.authority_profile.grace_sec) - float(self.runtime_seconds)),
                pnl_pct=float(pnl_pct),
                max_pnl_pct=float(self._max_pnl_pct),
                drawdown_from_peak_pct=float(self._drawdown_from_peak_pct),
                health=int(health),
                survival=float(survival),
                battlefield=int(advantage) if battlefield_valid and advantage is not None else None,
                battlefield_valid=bool(battlefield_valid),
                pe_threat=int(pe_threat),
                pe_threat_valid=pe_threat_valid,
                decay=int(decay_score),
                decay_delta=int(decay_score) - int(self._entry_decay_score or decay_score),
                decay_valid=decay_valid,
                thesis=0.0 if thesis_exit else 100.0,
                thesis_valid=thesis_valid,
                confirmation_state=str(authority_decision.get("confirmation_state", "MONITORING")),
                confirmation_age_sec=float(authority_decision.get("confirmation_age_sec", 0.0) or 0.0),
                action=str(authority_decision.get("action", AuthorityAction.MONITOR.value)),
                reason=str(authority_decision.get("reason", "")),
                confidence=int(authority_decision.get("confidence", 50) or 50),
                would_action=str(authority_decision.get("action", AuthorityAction.MONITOR.value)) if self.authority_shadow_mode else None,
                shadow_mode=bool(self.authority_shadow_mode),
            )
            snap.authority_state = self._authority_state
            should_authority_exit = (
                bool(self._last_individual_decision.action in {
                    AuthorityAction.EXIT.value,
                    AuthorityAction.PROTECT.value,
                })
                and self._last_individual_decision.effective_mode in {
                    IndividualAuthorityMode.PROTECTION_ONLY.value,
                    IndividualAuthorityMode.FULL_AUTHORITY.value,
                }
                and not self.authority_shadow_mode
            )

            if should_authority_exit:
                trigger_reason = str(self._last_individual_decision.reason or "authority_exit")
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
                            health_degraded = self._health_engine_degraded,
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

        self._last_check_completed_ts = time.time()

    def _update_profit_tracking(self, live_price: float, pnl_pct: float) -> None:
        self._max_price_since_entry = max(self._max_price_since_entry, float(live_price))
        self._max_pnl_pct = max(self._max_pnl_pct, float(pnl_pct))
        self._drawdown_from_peak_pct = max(0.0, self._max_pnl_pct - float(pnl_pct))
        if pnl_pct > 0:
            self._time_in_profit_sec += self.CHECK_INTERVAL
        elif live_price < self.entry_price:
            self._time_below_entry_sec += self.CHECK_INTERVAL

    def _metric(self, value, valid: bool, *, reason: str = "", source: str = "guardian") -> MetricValidity:
        return MetricValidity(
            value=value,
            valid=bool(valid),
            age_sec=self._price_age_sec,
            source=str(source or "guardian").upper(),
            reason=reason,
        )

    def _build_guardian_analysis(
        self,
        *,
        live_price: float,
        pnl_pct: float,
        health: int,
        health_valid: bool,
        health_reason: str,
        survival: float,
        survival_valid: bool,
        survival_reason: str,
        pe_threat: int,
        pe_threat_valid: bool,
        pe_threat_reason: str,
        bull_army: int,
        bear_army: int,
        advantage,
        battlefield_valid: bool,
        battlefield_reason: str,
        decay_score: int,
        decay_valid: bool,
        decay_reason: str,
        decay_label: str,
        decay_exit: bool,
        thesis_exit: bool,
        thesis_valid: bool,
        thesis_reason: str,
        trend_energy: int,
        trend_energy_valid: bool,
        trend_energy_reason: str,
        reversal_probability: int,
        reversal_probability_valid: bool,
        reversal_probability_reason: str,
        action: str,
        reason: str,
    ) -> TradeGuardianAnalysis:
        entry_side = "CE" if self.contract.upper().endswith("CE") else "PE" if self.contract.upper().endswith("PE") else "UNKNOWN"
        quantity = max(1, int(self.lots or 1) * int(self.lot_size or 75))
        pnl_rs = (float(live_price) - self.entry_price) * quantity
        decay_delta = None
        if self._entry_decay_score is not None:
            decay_delta = int(decay_score) - int(self._entry_decay_score)
        thesis_value = 0.0 if thesis_exit else 100.0
        price_valid = not self._price_stale and float(live_price or 0.0) > 0
        analysis = TradeGuardianAnalysis(
            alert_id=self.contract,
            trade_id=self.contract,
            contract=self.contract,
            strategy=self.strategy,
            side=entry_side,
            entry_price=float(self.entry_price),
            current_price=float(live_price),
            price_source=str(self._price_source or "UNKNOWN").upper(),
            price_age_sec=self._price_age_sec,
            price_valid=price_valid,
            pnl_pct=float(pnl_pct),
            pnl_rs=float(pnl_rs),
            max_pnl_pct=float(self._max_pnl_pct),
            drawdown_from_peak_pct=float(self._drawdown_from_peak_pct),
            time_in_profit_sec=float(self._time_in_profit_sec),
            time_below_entry_sec=float(self._time_below_entry_sec),
            health_score=self._metric(int(health), health_valid, source="guardian", reason=health_reason),
            survival_score=self._metric(float(survival), survival_valid, source="guardian", reason=survival_reason),
            pe_threat=self._metric(int(pe_threat), pe_threat_valid, source="guardian", reason=pe_threat_reason),
            battlefield_advantage=self._metric(
                int(advantage) if advantage is not None else None,
                battlefield_valid,
                source="battlefield",
                reason=battlefield_reason,
            ),
            decay_score=self._metric(
                int(decay_score),
                decay_valid,
                source="guardian",
                reason=(f"{decay_reason}|{decay_label}|exit={str(bool(decay_exit)).lower()}|delta={decay_delta}"
                        if decay_reason not in {"", "ok"} else f"{decay_label}|exit={str(bool(decay_exit)).lower()}|delta={decay_delta}"),
            ),
            thesis_integrity=self._metric(
                float(thesis_value),
                thesis_valid,
                source="thesis",
                reason=thesis_reason if thesis_reason else ("thesis_exit" if thesis_exit else "ok"),
            ),
            trend_energy=self._metric(
                int(trend_energy),
                trend_energy_valid,
                source="guardian",
                reason=trend_energy_reason,
            ),
            reversal_probability=self._metric(
                int(reversal_probability),
                reversal_probability_valid,
                source="guardian",
                reason=reversal_probability_reason,
            ),
            recommended_action=str(action or "HOLD"),
            recommendation_reason=str(reason or ""),
            updated_at=utcnow_iso(),
            entry_baselines={
                "entry_health": self._entry_health,
                "entry_survival": self._entry_survival,
                "entry_decay_score": self._entry_decay_score,
                "entry_trend_energy": self._entry_trend_energy,
                "entry_battlefield_advantage": self._entry_battlefield_advantage,
                "entry_pe_threat": self._entry_pe_threat,
                "entry_thesis_state": self._entry_thesis_state,
                "bull_army": int(bull_army),
                "bear_army": int(bear_army),
            },
        )
        return analysis

    def _log_battlefield_state(self, valid: bool, advantage, reason: str) -> None:
        now_ts = time.time()
        state = f"{valid}|{advantage}|{reason}"
        if state != self._battlefield_state_last_logged or (now_ts - self._battlefield_last_log_ts) > 60.0:
            self._battlefield_state_last_logged = state
            self._battlefield_last_log_ts = now_ts
            _log(
                f"[BattlefieldState] contract={self.contract} valid={str(valid).lower()} "
                f"advantage={advantage} reason={reason}"
            )

    def _determine_authority_state(
        self,
        *,
        health: int,
        health_valid: bool,
        survival: float,
        survival_valid: bool,
        pe_threat: int,
        pe_threat_valid: bool,
        advantage,
        battlefield_valid: bool,
        thesis_exit: bool,
        thesis_valid: bool,
        decay_score: int,
        decay_exit: bool,
        decay_valid: bool,
        pnl_pct: float,
        live_price: float,
    ) -> str:
        if self.runtime_seconds < self.auth_entry_grace_sec:
            return "ENTRY_GRACE"
        emergency = (
            not self._price_stale
            and health_valid
            and survival_valid
            and pe_threat_valid
            and (
                (health < self.auth_emergency_health_thresh and survival < 45 and pnl_pct <= -12.0)
                or (pe_threat >= self.auth_emergency_pe_thresh and health < 35)
            )
        )
        if emergency:
            return "EMERGENCY_EXIT"
        if self._max_pnl_pct >= self.auth_profit_lock_min_pct and self._drawdown_from_peak_pct >= self.auth_profit_drawdown_pct:
            return "PROFIT_PROTECTION"
        if any(v > 0 for v in self._authority_bad_counts.values()) or (thesis_valid and thesis_exit) or (battlefield_valid and advantage is not None and int(advantage) < self.auth_advantage_thresh) or (decay_valid and decay_exit):
            return "DETERIORATION_CONFIRMING"
        if not (health_valid and survival_valid and pe_threat_valid and battlefield_valid and thesis_valid and decay_valid):
            return "DEGRADED"
        return "MONITORING"

    def _should_run_authority_evaluation(
        self,
        *,
        now_ts: Optional[float] = None,
        health: Optional[int] = None,
        health_valid: bool = True,
        survival: Optional[float] = None,
        survival_valid: bool = True,
        pe_threat: Optional[int] = None,
        pe_threat_valid: bool = True,
        pnl_pct: Optional[float] = None,
    ) -> bool:
        now_ts = float(now_ts if now_ts is not None else time.time())
        if self._last_individual_decision is None or self._authority_last_eval_ts <= 0:
            return True
        emergency_now = bool(
            health is not None
            and survival is not None
            and pnl_pct is not None
            and health_valid
            and survival_valid
            and pe_threat_valid
            and (
                (int(health) < self.auth_emergency_health_thresh and float(survival) < 45 and float(pnl_pct) <= self.authority_profile.emergency_loss_pct)
                or (pe_threat is not None and int(pe_threat) >= self.auth_emergency_pe_thresh and int(health) < 35)
            )
        )
        if emergency_now:
            return True
        return (now_ts - self._authority_last_eval_ts) >= self.authority_profile.authority_eval_interval_sec

    def _evaluate_authority_exit(
        self,
        *,
        analysis: TradeGuardianAnalysis,
        health: int,
        health_valid: bool,
        survival: float,
        survival_valid: bool,
        pe_threat: int,
        pe_threat_valid: bool,
        advantage,
        battlefield_valid: bool,
        thesis_exit: bool,
        thesis_valid: bool,
        decay_score: int,
        decay_label: str,
        decay_exit: bool,
        decay_valid: bool,
        pnl_pct: float,
        live_price: float,
    ) -> dict:
        now_ts = time.time()
        in_grace = self.runtime_seconds < self.authority_profile.grace_sec
        decay_delta = int(decay_score) - int(self._entry_decay_score or decay_score)
        emergency = (
            not self._price_stale
            and health_valid
            and survival_valid
            and pe_threat_valid
            and (
                (health < self.auth_emergency_health_thresh and survival < 45 and pnl_pct <= self.authority_profile.emergency_loss_pct)
                or (pe_threat >= self.auth_emergency_pe_thresh and health < 35)
            )
        )
        effective_mode = self.effective_authority_mode
        if effective_mode in {
            IndividualAuthorityMode.ADVISORY.value,
            IndividualAuthorityMode.MANUAL_HOLD.value,
        }:
            return {
                "should_exit": False,
                "reason": "advisory_only",
                "action": AuthorityAction.MONITOR.value,
                "confirmation_state": effective_mode,
                "confirmation_age_sec": 0.0,
                "confidence": 35,
            }
        if emergency:
            reasons = []
            if health < self.auth_emergency_health_thresh:
                reasons.append(f"Health {health}<{self.auth_emergency_health_thresh}")
            if pe_threat >= self.auth_emergency_pe_thresh:
                reasons.append(f"PE Threat {pe_threat}>{self.auth_emergency_pe_thresh}")
            return {
                "should_exit": effective_mode in {
                    IndividualAuthorityMode.PROTECTION_ONLY.value,
                    IndividualAuthorityMode.FULL_AUTHORITY.value,
                },
                "reason": "Emergency Exit: " + ", ".join(reasons or ["critical deterioration"]),
                "action": AuthorityAction.EXIT.value,
                "confirmation_state": "EMERGENCY_EXIT",
                "confirmation_age_sec": 0.0,
                "confidence": 95,
            }

        if in_grace:
            for key in self._authority_bad_counts:
                self._authority_bad_counts[key] = 0
                self._authority_bad_since[key] = None
            return {
                "should_exit": False,
                "reason": f"ENTRY_GRACE {int(self.runtime_seconds)}s<{self.authority_profile.grace_sec}s",
                "action": AuthorityAction.HOLD.value,
                "confirmation_state": "ENTRY_GRACE",
                "confirmation_age_sec": 0.0,
                "confidence": 80,
            }

        degraded_metrics = _analysis_degraded_metrics(analysis)
        if degraded_metrics:
            return {
                "should_exit": False,
                "reason": f"risk_engine_degraded:{','.join(degraded_metrics)}",
                "action": AuthorityAction.MONITOR.value,
                "confirmation_state": "DEGRADED",
                "confirmation_age_sec": 0.0,
                "confidence": 20,
            }

        conditions = {
            "health": bool(health_valid and survival_valid and health < self.auth_health_thresh and (survival < 45 or pnl_pct <= 0)),
            "pe_threat": bool(pe_threat_valid and pe_threat > self.auth_pe_thresh),
            "thesis": bool(thesis_valid and thesis_exit),
            "decay": bool(
                decay_valid
                and decay_exit
                and decay_score >= 70
                and decay_delta >= 10
                and (pnl_pct <= 0 or self._drawdown_from_peak_pct >= 2.0 or self._max_pnl_pct >= 5.0)
            ),
            "advantage": bool(
                battlefield_valid
                and advantage is not None
                and int(advantage) <= -10
                and survival < 45
            ),
        }
        for key, bad in conditions.items():
            self._authority_bad_counts[key] = self._authority_bad_counts.get(key, 0) + 1 if bad else 0
            if bad:
                if self._authority_bad_since.get(key) is None:
                    self._authority_bad_since[key] = now_ts
            else:
                self._authority_bad_since[key] = None

        confirmed = {
            "health": self._authority_bad_counts["health"] >= self.authority_profile.confirmation_required
            or ((self._authority_bad_since["health"] or now_ts) and self._authority_bad_since["health"] is not None and (now_ts - self._authority_bad_since["health"]) >= self.authority_profile.confirmation_window_sec),
            "pe_threat": self._authority_bad_counts["pe_threat"] >= self.authority_profile.confirmation_required
            or ((self._authority_bad_since["pe_threat"] or now_ts) and self._authority_bad_since["pe_threat"] is not None and (now_ts - self._authority_bad_since["pe_threat"]) >= self.authority_profile.confirmation_window_sec),
            "advantage": self._authority_bad_counts["advantage"] >= self.authority_profile.confirmation_required
            or ((self._authority_bad_since["advantage"] or now_ts) and self._authority_bad_since["advantage"] is not None and (now_ts - self._authority_bad_since["advantage"]) >= self.authority_profile.confirmation_window_sec),
            "decay": self._authority_bad_counts["decay"] >= self.authority_profile.confirmation_required
            or ((self._authority_bad_since["decay"] or now_ts) and self._authority_bad_since["decay"] is not None and (now_ts - self._authority_bad_since["decay"]) >= self.authority_profile.confirmation_window_sec),
            "thesis": self._authority_bad_counts["thesis"] >= 2
            or ((self._authority_bad_since["thesis"] or now_ts) and self._authority_bad_since["thesis"] is not None and (now_ts - self._authority_bad_since["thesis"]) >= self.authority_profile.confirmation_window_sec),
        }
        confirmation_age_sec = max(
            [
                (now_ts - ts)
                for ts in self._authority_bad_since.values()
                if ts is not None
            ] or [0.0]
        )

        if self._max_pnl_pct >= self.authority_profile.profit_protection_start_pct and self._drawdown_from_peak_pct >= self.authority_profile.peak_drawdown_trigger_pct:
            if confirmed["health"] or confirmed["advantage"] or confirmed["decay"] or confirmed["thesis"]:
                return {
                    "should_exit": effective_mode in {
                        IndividualAuthorityMode.PROTECTION_ONLY.value,
                        IndividualAuthorityMode.FULL_AUTHORITY.value,
                    },
                    "reason": f"Profit protection: peak {self._max_pnl_pct:.1f}% drawdown {self._drawdown_from_peak_pct:.1f}%",
                    "action": AuthorityAction.PROTECT.value,
                    "confirmation_state": "PROFIT_PROTECTION",
                    "confirmation_age_sec": float(confirmation_age_sec),
                    "confidence": 85,
                }

        trigger_parts = []
        if confirmed["health"] and (confirmed["advantage"] or confirmed["decay"] or confirmed["pe_threat"] or confirmed["thesis"]):
            trigger_parts.append(f"Health {health}<{self.auth_health_thresh}")
        if confirmed["pe_threat"] and (confirmed["health"] or confirmed["thesis"]):
            trigger_parts.append(f"PE Threat {pe_threat}>{self.auth_pe_thresh}")
        if confirmed["advantage"] and (confirmed["health"] or confirmed["decay"] or confirmed["thesis"]):
            trigger_parts.append(f"Advantage {int(advantage)}<=-10 confirmed")
        if confirmed["decay"] and (confirmed["health"] or confirmed["advantage"] or confirmed["thesis"]):
            trigger_parts.append(f"Decay {decay_score}/100 {decay_label} delta={decay_delta}")
        if confirmed["thesis"]:
            trigger_parts.append("Thesis broken")

        if trigger_parts:
            action = AuthorityAction.EXIT.value
            if effective_mode == IndividualAuthorityMode.PROTECTION_ONLY.value and not (
                confirmed["health"] or confirmed["pe_threat"] or confirmed["thesis"]
            ):
                action = AuthorityAction.MONITOR.value
            return {
                "should_exit": action == AuthorityAction.EXIT.value,
                "reason": ", ".join(trigger_parts),
                "action": action,
                "confirmation_state": "CONFIRMED",
                "confirmation_age_sec": float(confirmation_age_sec),
                "confidence": 78,
            }

        return {
            "should_exit": False,
            "reason": (
                f"monitor counts health={self._authority_bad_counts['health']} "
                f"adv={self._authority_bad_counts['advantage']} "
                f"pe={self._authority_bad_counts['pe_threat']} "
                f"decay={self._authority_bad_counts['decay']} "
                f"thesis={self._authority_bad_counts['thesis']}"
            ),
            "action": AuthorityAction.MONITOR.value,
            "confirmation_state": "MONITORING",
            "confirmation_age_sec": float(confirmation_age_sec),
            "confidence": 50,
        }

    def _log_authority_state(
        self,
        *,
        health: int,
        survival: float,
        pe_threat: int,
        advantage,
        battlefield_valid: bool,
        decay_score: int,
        decay_label: str,
        pnl_pct: float,
        decision: dict,
    ) -> None:
        now_ts = time.time()
        key = f"{self._authority_state}|{decision.get('should_exit')}|{health}|{pe_threat}|{advantage}|{decay_score}"
        if key != self._authority_state_last_logged or (now_ts - self._authority_last_log_ts) > 30.0:
            self._authority_state_last_logged = key
            self._authority_last_log_ts = now_ts
            _log(
                f"[AuthorityMode] contract={self.contract} state={self._authority_state} "
                f"exit={str(bool(decision.get('should_exit'))).lower()} health={health} "
                f"survival={survival:.1f} pe_threat={pe_threat} advantage={advantage} "
                f"battlefield_valid={str(battlefield_valid).lower()} decay={decay_score} "
                f"label={decay_label} pnl_pct={pnl_pct:.2f} peak_pnl_pct={self._max_pnl_pct:.2f} "
                f"drawdown_pct={self._drawdown_from_peak_pct:.2f} counts={self._authority_bad_counts} "
                f"reason={decision.get('reason')}"
            )

    def _log_sl_state(
        self,
        *,
        source: str,
        original_hard_sl: Optional[float] = None,
        guardian_dynamic_sl: Optional[float] = None,
        authority_protection_sl: Optional[float] = None,
        manual_sl: Optional[float] = None,
    ) -> None:
        _log(
            f"[SLState] contract={self.contract} original_hard_sl={original_hard_sl} "
            f"guardian_dynamic_sl={guardian_dynamic_sl if guardian_dynamic_sl is not None else self.current_sl:.2f} "
            f"manual_sl={manual_sl} authority_protection_sl={authority_protection_sl} "
            f"effective_sl={self.current_sl:.2f} source={source}"
        )

    def _log_sl_mutation(
        self,
        *,
        old_sl: float,
        new_sl: float,
        current_price: float,
        pnl_pct: float,
        survival: float,
        action_source: str,
        reason: str,
    ) -> None:
        _log(
            f"[SLMutation] contract={self.contract} strategy={self.strategy} "
            f"authority_state={self._authority_state} runtime_sec={self.runtime_seconds:.1f} "
            f"entry={self.entry_price:.2f} current_price={current_price:.2f} pnl_pct={pnl_pct:.2f} "
            f"mfe_pct={self._max_pnl_pct:.2f} old_sl={old_sl:.2f} new_sl={new_sl:.2f} "
            f"survival={survival:.1f} action_source={action_source} reason={reason}"
        )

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
            _old_sl = self.current_sl
            self.current_sl = new_sl_floor
            sl_moved = True
            _pnl_pct = ((price - self.entry_price) / self.entry_price * 100.0) if self.entry_price > 0 else 0.0
            self._log_sl_mutation(
                old_sl=_old_sl,
                new_sl=new_sl_floor,
                current_price=price,
                pnl_pct=_pnl_pct,
                survival=0.0,
                action_source="TARGET_TRAIL",
                reason=f"target_progress={progress*100:.0f}% old_target={old_target:.2f} new_target={new_target:.2f}",
            )
            self._log_sl_state(source="TARGET_TRAIL")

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
            health_degraded=self._health_engine_degraded,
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
            resolved = api_helper.resolve_live_price(
                self.contract,
                max_ws_age_sec=5.0,
                allow_rest_fallback=True,
                rest_min_interval_sec=1.0,
                allow_db_stale=False,
            )
        except Exception as exc:
            get_logger("guardian").exception("Guardian live price resolution failed for %s", self.contract)
            self._price_source = "ERROR"
            self._price_stale = True
            self._price_age_sec = None
            self._consecutive_stale_checks += 1
            return 0.0

        price = float(resolved.get("price") or 0.0)
        source = str(resolved.get("source") or "UNKNOWN")
        age_sec = resolved.get("age_sec")
        is_fresh = bool(resolved.get("is_fresh", False))
        tick_ts = resolved.get("tick_ts")
        prev_source = self._price_source
        prev_age_sec = self._price_age_sec
        self._last_price_resolved_at = time.time()

        self._price_source = source
        self._price_stale = not is_fresh
        self._price_age_sec = float(age_sec) if age_sec is not None else None
        self._last_price = price
        self._last_price_ts = tick_ts
        if is_fresh and price > 0:
            self._last_fresh_price_ts = tick_ts or datetime.now()
            self._consecutive_stale_checks = 0
        else:
            self._consecutive_stale_checks += 1

        if source == "REST" and prev_source != "REST":
            _log(
                f"[GuardianPriceFailover] contract={self.contract} from={prev_source or 'UNKNOWN'} "
                f"to=REST ws_age={prev_age_sec if prev_age_sec is not None else 'unknown'} "
                f"rest_success={str(bool(price > 0)).lower()} price={price:.2f} "
                f"timestamp={datetime.now().isoformat(timespec='seconds')}"
            )
            self._last_failover_state = {
                "from": prev_source or "UNKNOWN",
                "to": "REST",
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                "ws_age": prev_age_sec,
                "price": price,
            }
        elif source == "WS" and prev_source == "REST":
            _log(
                f"[GuardianPriceFailover] contract={self.contract} from=REST to=WS "
                f"ws_age={self._price_age_sec if self._price_age_sec is not None else 0.0} "
                f"rest_success=true price={price:.2f} timestamp={datetime.now().isoformat(timespec='seconds')}"
            )

        _now = time.time()
        if (
            self._price_log_state.get("source") != source
            or self._price_log_state.get("stale") != self._price_stale
            or (_now - float(self._price_log_state.get("ts", 0.0) or 0.0)) > 30.0
        ):
            self._price_log_state = {"source": source, "stale": self._price_stale, "ts": _now}
            _log(
                f"[GuardianPrice] contract={self.contract} price={price:.2f} source={source} "
                f"age_ms={0 if age_sec is None else int(float(age_sec) * 1000)} "
                f"fresh={str(is_fresh).lower()} rest_attempted={resolved.get('rest_attempted', False)} "
                f"rest_throttled={resolved.get('rest_throttled', False)}"
            )
        return price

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
            get_logger("guardian").exception("Guardian candle read failed for %s", contract)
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
        _log("[Watchdog] Guardian Watchdog started - interval=%ds" % self.INTERVAL)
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
            _global_mode = getattr(_auth_ah, "_GLOBAL_AUTHORITY_SETTINGS", {}).get("mode", self._mgr._global_mode)
            _shadow_mode = getattr(_auth_ah, "_GLOBAL_AUTHORITY_SETTINGS", {}).get("shadow_mode", self._mgr._shadow_mode)
            with self._mgr._lock:
                for _auth_bot in self._mgr._guardians.values():
                    if _auth_bot.is_alive():
                        _auth_bot.set_authority_configuration(
                            global_mode=_global_mode,
                            shadow_mode=_shadow_mode,
                            legacy_bool=bool(_global_auth),
                        )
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
                _db = str(DB_PATH)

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
                        configured_mode   = getattr(self._mgr, "_individual_overrides", {}).get(contract),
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
                        _log(f"[WatchdogRestart] event=ATTEMPT contract={contract} detail={_wd_detail}")
                        time.sleep(0.05)
                        with self._mgr._lock:
                            _restarted_bot = self._mgr._guardians.get(contract)
                            _restart_alive = bool(_restarted_bot and _restarted_bot.is_alive())
                        if _restart_alive:
                            _log(
                                f"[WatchdogRestart] event=SUCCESS contract={contract} "
                                f"detail={_wd_detail} total_restarts={self.restart_count}"
                            )
                            self._last_restarts.append({
                                "contract": contract,
                                "ts":       _dt.now().strftime("%H:%M:%S"),
                                "entry":    entry,
                            })
                        else:
                            _log(
                                f"[WatchdogRestart] event=FAILED contract={contract} "
                                f"detail={_wd_detail} reason=thread_not_alive_after_start"
                            )
                except Exception as _re:
                    _log(f"[WatchdogRestart] event=FAILED contract={contract} reason={type(_re).__name__}:{_re}")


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
        self._global_mode = GlobalAuthorityMode.SELECTIVE.value
        self._global_state = GlobalAuthorityState.NORMAL.value
        self._global_state_context: Dict[str, Any] = {}
        self._shadow_mode = False
        self._individual_overrides: Dict[str, str] = {}
        self._runtime_state_cache: Dict[str, dict] = {}
        self._global_config = GlobalAuthorityConfig()
        self._last_global_decision = None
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
                        authority_mode: bool = False,
                        configured_mode: str | None = None,
                        manual_override: str | None = None,
                        restored_authority_state: dict | None = None,
                        trail_enabled: bool = True,
                        trail_trigger_pct: float = 0.60,
                        trail_extension_step_pct: float = 0.60,
                        trail_sl_lock_pct: float = 0.50) -> bool:
        """Start a guardian for `contract`. Returns True if newly started."""
        with self._lock:
            if contract in self._guardians and self._guardians[contract].is_alive():
                return False   # already running
            restored_authority_state = restored_authority_state or self._runtime_state_cache.get(contract)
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
            if configured_mode is None and manual_override is None and restored_authority_state and restored_authority_state.get("configured_authority_mode") is None:
                migrated_mode = migrate_legacy_individual_mode(
                    authority_mode,
                    global_mode=self._global_mode,
                    profile=bot.authority_profile,
                )
                _log(
                    f"[AuthorityMigration] alert_id={contract} legacy_value={bool(authority_mode)} "
                    f"migrated_mode={migrated_mode} source=runtime_restore timestamp={utcnow_iso()}"
                )
                configured_mode = migrated_mode
            # v84: every new Guardian now starts with whatever the global
            # Authority Mode toggle in the sidebar is set to, instead of
            # always defaulting to False. The per-alert toggle in each TPC
            # card can still override this individually after the fact.
            bot.set_authority_configuration(
                configured_mode=configured_mode or (IndividualAuthorityMode.FULL_AUTHORITY.value if authority_mode else IndividualAuthorityMode.INHERIT_GLOBAL.value),
                manual_override=manual_override,
                global_mode=self._global_mode,
                global_state=self._global_state,
                shadow_mode=self._shadow_mode,
                legacy_bool=authority_mode,
            )
            bot.restore_authority_runtime_state(restored_authority_state)
            if partial_booking_enabled and target_price > 0:
                _log(f"[Guardian:{contract}] Partial booking: "
                     f"{partial_booking_pct}% exit at Target 1 ₹{target_price:.2f}")
            bot.start()
            self._guardians[contract] = bot
            return True

    def configure_global_authority(
        self,
        *,
        global_mode: Any = None,
        global_state: Any = None,
        state_context: Optional[dict[str, Any]] = None,
        shadow_mode: Optional[bool] = None,
    ) -> None:
        with self._lock:
            if global_mode is not None:
                self._global_mode = normalize_global_mode(global_mode)
            if global_state is not None:
                self._global_state = str(global_state or GlobalAuthorityState.NORMAL.value).upper()
            if state_context is not None and isinstance(state_context, dict):
                self._global_state_context = dict(state_context)
            if shadow_mode is not None:
                self._shadow_mode = bool(shadow_mode)
                self._global_config.shadow_mode = bool(shadow_mode)
            bots = list(self._guardians.values())
        for bot in bots:
            if bot.is_alive():
                bot.set_authority_configuration(
                    global_mode=self._global_mode,
                    global_state=self._global_state,
                    shadow_mode=self._shadow_mode,
                )

    def set_global_authority_mode(
        self,
        *,
        request: Optional[dict] = None,
        global_mode: Any = None,
        global_state: Any = None,
        state_context: Optional[dict[str, Any]] = None,
        shadow_mode: Optional[bool] = None,
    ) -> dict:
        self.configure_global_authority(
            global_mode=global_mode,
            global_state=global_state,
            state_context=state_context,
            shadow_mode=shadow_mode,
        )
        with self._lock:
            bots = [bot for bot in self._guardians.values() if bot.is_alive()]
        guardian_acks = []
        if request:
            for bot in bots:
                guardian_acks.append(
                    bot.apply_authority_mode_request(
                        request_id=str(request.get("request_id", "")),
                        scope="GLOBAL",
                        requested_mode=str(request.get("requested_mode", global_mode or self._global_mode)),
                        requested_at=str(request.get("requested_at", "")),
                        trade_id=str(bot.contract),
                        global_mode=self._global_mode,
                        global_state=self._global_state,
                        shadow_mode=self._shadow_mode,
                    )
                )
        success = True
        reason = "global_mode_applied"
        if request and not bots:
            reason = "global_mode_saved_no_active_guardians"
        if request:
            record_authority_mode_apply(
                scope="GLOBAL",
                request_id=str(request.get("request_id", "")),
                success=success,
                reason=reason,
                configured_mode=str(self._global_mode),
                effective_mode=str(self._global_state),
                guardian_acks=guardian_acks,
            )
        return {
            "success": success,
            "reason": reason,
            "configured_mode": str(self._global_mode),
            "effective_mode": str(self._global_state),
            "guardian_acks": guardian_acks,
            "active_guardians": len(bots),
        }

    def set_individual_override(self, contract: str, mode: Any) -> None:
        normalized = normalize_individual_mode(mode)
        with self._lock:
            self._individual_overrides[contract] = normalized
            bot = self._guardians.get(contract)
        if bot and bot.is_alive():
            bot.set_authority_configuration(manual_override=normalized)

    def set_individual_authority_mode(
        self,
        contract: str,
        mode: Any,
        *,
        request: Optional[dict] = None,
    ) -> dict:
        normalized = normalize_individual_mode(mode)
        with self._lock:
            self._individual_overrides[contract] = normalized
            bot = self._guardians.get(contract)
        guardian_ack = None
        if bot and bot.is_alive():
            if request:
                guardian_ack = bot.apply_authority_mode_request(
                    request_id=str(request.get("request_id", "")),
                    scope="INDIVIDUAL",
                    requested_mode=str(request.get("requested_mode", normalized)),
                    requested_at=str(request.get("requested_at", "")),
                    trade_id=str(contract),
                    manual_override=normalized,
                )
            else:
                bot.set_authority_configuration(manual_override=normalized)
        success = bool(bot and bot.is_alive())
        reason = "guardian_applied" if success else "override_saved_guardian_not_running"
        if request:
            record_authority_mode_apply(
                scope="INDIVIDUAL",
                request_id=str(request.get("request_id", "")),
                success=success,
                reason=reason,
                configured_mode=str(normalized),
                effective_mode=str((guardian_ack or {}).get("effective_mode", "")),
                trade_id=str(contract),
                guardian_acks=[guardian_ack] if guardian_ack else [],
            )
        return {
            "success": success,
            "reason": reason,
            "configured_mode": str(normalized),
            "effective_mode": str((guardian_ack or {}).get("effective_mode", "")),
            "guardian_acks": [guardian_ack] if guardian_ack else [],
        }

    def stop_guardian(self, contract: str):
        """Stop and remove the guardian for `contract`."""
        with self._lock:
            bot = self._guardians.pop(contract, None)
        if bot:
            try:
                self._runtime_state_cache[contract] = bot.export_authority_runtime_state()
            except Exception:
                pass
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
        results = {c: self._guardians[c].get_status()
                   for c in contracts if c in self._guardians}
        for contract, bot in list(getattr(self, "_guardians", {}).items()):
            try:
                self._runtime_state_cache[contract] = bot.export_authority_runtime_state()
            except Exception:
                pass
        return results

    def get_guardian_status(self, contract: str) -> Optional[dict]:
        with self._lock:
            bot = self._guardians.get(contract)
        if not bot:
            return None
        status = bot.get_status()
        try:
            self._runtime_state_cache[contract] = bot.export_authority_runtime_state()
        except Exception:
            pass
        return status

    def get_all_runtime_states(self) -> Dict[str, dict]:
        with self._lock:
            bots = {contract: bot for contract, bot in self._guardians.items()}
        states = {contract: bot.export_authority_runtime_state() for contract, bot in bots.items()}
        self._runtime_state_cache.update(states)
        return states

    def evaluate_global_authority(self, active_alerts: list[dict], pnl_summary: dict, system_snapshot: dict) -> dict:
        statuses = self.get_all_status()
        guardian_items = list(statuses.values())
        portfolio = build_portfolio_risk_snapshot(active_alerts, guardian_items, pnl_summary)
        ranked = rank_trade_risk(
            [
                {
                    "trade_id": item.get("contract"),
                    "contract": item.get("contract"),
                    "risk_score": int(item.get("authority_risk_score", 0) or 0),
                    "pnl_pct": float(item.get("pnl_pct", 0.0) or 0.0),
                    "authority_state": item.get("authority_state", "UNKNOWN"),
                }
                for item in guardian_items
            ]
        )
        system = build_system_risk_snapshot(
            broker_status=system_snapshot.get("broker_status", "UNKNOWN"),
            websocket_status=system_snapshot.get("websocket_status", "UNKNOWN"),
            market_data_status=system_snapshot.get("market_data_status", "UNKNOWN"),
            candle_status=system_snapshot.get("candle_status", "UNKNOWN"),
            strategy_engine_age=system_snapshot.get("strategy_engine_age"),
            circuit_breaker_state=system_snapshot.get("circuit_breaker_state", "UNKNOWN"),
            recovery_state=system_snapshot.get("recovery_state", "UNKNOWN"),
            guardian_watchdog_state="RUNNING" if self.watchdog_running else "STOPPED",
            db_health=system_snapshot.get("db_health", "UNKNOWN"),
            last_tick_age=system_snapshot.get("last_tick_age"),
            required_symbol_freshness=system_snapshot.get("required_symbol_freshness"),
            session_valid=bool(system_snapshot.get("session_valid")),
            auth_valid=bool(system_snapshot.get("auth_valid")),
            websocket_connected=bool(system_snapshot.get("websocket_connected")),
            websocket_fresh=bool(system_snapshot.get("websocket_fresh")),
            rest_state=system_snapshot.get("rest_state", "UNKNOWN"),
            rest_rate_limited=bool(system_snapshot.get("rest_rate_limited")),
            history_state=system_snapshot.get("history_state", "UNKNOWN"),
            startup_in_progress=bool(system_snapshot.get("startup_in_progress")),
            startup_phase=system_snapshot.get("startup_phase", "UNKNOWN"),
        )
        decision = decide_global_authority(
            global_mode=self._global_mode,
            portfolio=portfolio,
            system=system,
            ranked_trades=ranked,
            config=self._global_config,
            previous_state=self._global_state,
            machine_context=self._global_state_context,
        )
        self._last_global_decision = decision
        self._global_state = decision.global_state
        self._global_state_context = dict(decision.machine_context or {})
        return {
            "mode": self._global_mode,
            "state": decision.global_state,
            "shadow_mode": bool(self._shadow_mode),
            "config": self._global_config.to_dict(),
            "portfolio": portfolio.to_dict(),
            "system": system.to_dict(),
            "decision": decision.to_dict(),
            "machine_context": dict(self._global_state_context),
            "ranked_trades": ranked,
        }

    def get_authority_snapshot(self) -> dict:
        return {
            "global_mode": self._global_mode,
            "global_state": self._global_state,
            "machine_context": dict(self._global_state_context),
            "shadow_mode": bool(self._shadow_mode),
            "individual_overrides": dict(self._individual_overrides),
            "last_global_decision": self._last_global_decision.to_dict() if self._last_global_decision else {},
        }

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
