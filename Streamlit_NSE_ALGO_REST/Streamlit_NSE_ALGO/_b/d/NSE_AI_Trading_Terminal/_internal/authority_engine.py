from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Optional


class IndividualAuthorityMode(str, Enum):
    INHERIT_GLOBAL = "INHERIT_GLOBAL"
    ADVISORY = "ADVISORY"
    PROTECTION_ONLY = "PROTECTION_ONLY"
    FULL_AUTHORITY = "FULL_AUTHORITY"
    MANUAL_HOLD = "MANUAL_HOLD"


class GlobalAuthorityMode(str, Enum):
    OFF = "OFF"
    SELECTIVE = "SELECTIVE"
    FULL = "FULL"
    EMERGENCY = "EMERGENCY"


class GlobalAuthorityActionPolicy(str, Enum):
    RECOMMENDATION_ONLY = "RECOMMENDATION_ONLY"
    SHADOW = "SHADOW"
    APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
    AUTOMATIC = "AUTOMATIC"


class GlobalAuthorityState(str, Enum):
    NORMAL = "NORMAL"
    CAUTION = "CAUTION"
    CAUTIOUS = "CAUTION"
    DEFENSIVE = "DEFENSIVE"
    LOCKDOWN = "LOCKDOWN"
    RECOVERY = "RECOVERY"


class EntryGateState(str, Enum):
    ALLOW_NEW_ALERTS = "ALLOW_NEW_ALERTS"
    CAUTION_NEW_ALERTS = "CAUTION_NEW_ALERTS"
    BLOCK_NEW_ALERTS = "BLOCK_NEW_ALERTS"


class AuthorityAction(str, Enum):
    HOLD = "HOLD"
    MONITOR = "MONITOR"
    TRAIL = "TRAIL"
    PROTECT = "PROTECT"
    EXIT = "EXIT"
    NONE_SHADOW = "NONE_SHADOW"


@dataclass
class MetricValidity:
    value: Any
    valid: bool
    age_sec: Optional[float] = None
    source: str = "UNKNOWN"
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class IndividualAuthorityProfile:
    name: str
    grace_sec: int
    authority_eval_interval_sec: int
    confirmation_window_sec: int
    confirmation_required: int
    profit_protection_start_pct: float
    peak_drawdown_trigger_pct: float
    emergency_loss_pct: float
    critical_metrics: tuple[str, ...]
    default_mode: str = IndividualAuthorityMode.INHERIT_GLOBAL.value

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TradeGuardianAnalysis:
    alert_id: str
    trade_id: str
    contract: str
    strategy: str
    side: str
    entry_price: float
    current_price: float
    price_source: str
    price_age_sec: Optional[float]
    price_valid: bool
    pnl_pct: float
    pnl_rs: float
    max_pnl_pct: float
    drawdown_from_peak_pct: float
    time_in_profit_sec: float
    time_below_entry_sec: float
    health_score: MetricValidity
    survival_score: MetricValidity
    pe_threat: MetricValidity
    battlefield_advantage: MetricValidity
    decay_score: MetricValidity
    thesis_integrity: MetricValidity
    trend_energy: MetricValidity
    reversal_probability: MetricValidity
    recommended_action: str
    recommendation_reason: str
    updated_at: str
    entry_baselines: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        for key in (
            "health_score",
            "survival_score",
            "pe_threat",
            "battlefield_advantage",
            "decay_score",
            "thesis_integrity",
            "trend_energy",
            "reversal_probability",
        ):
            value = getattr(self, key)
            if hasattr(value, "to_dict"):
                payload[key] = value.to_dict()
        return payload


@dataclass
class IndividualAuthorityDecision:
    alert_id: str
    trade_id: str
    timestamp: str
    configured_mode: str
    effective_mode: str
    authority_state: str
    hold_runtime_sec: float
    grace_remaining_sec: float
    pnl_pct: float
    max_pnl_pct: float
    drawdown_from_peak_pct: float
    health: Optional[int]
    survival: Optional[float]
    battlefield: Optional[int]
    battlefield_valid: bool
    pe_threat: Optional[int]
    pe_threat_valid: bool
    decay: Optional[int]
    decay_delta: Optional[int]
    decay_valid: bool
    thesis: Optional[float]
    thesis_valid: bool
    confirmation_state: str
    confirmation_age_sec: float
    action: str
    reason: str
    confidence: int
    would_action: Optional[str] = None
    shadow_mode: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PortfolioRiskSnapshot:
    total_open_positions: int = 0
    capital_used: float = 0.0
    total_unrealized_pnl: float = 0.0
    total_realized_pnl: float = 0.0
    daily_pnl: float = 0.0
    daily_drawdown: float = 0.0
    max_daily_drawdown: float = 0.0
    gross_exposure: float = 0.0
    directional_exposure: dict[str, int] = field(default_factory=dict)
    ce_exposure: int = 0
    pe_exposure: int = 0
    same_direction_count: int = 0
    strategy_concentration: dict[str, int] = field(default_factory=dict)
    contract_concentration: dict[str, int] = field(default_factory=dict)
    correlated_trade_count: int = 0
    weak_guardian_count: int = 0
    strong_guardian_count: int = 0
    stale_price_trade_count: int = 0
    premium_exposure: float = 0.0
    capital_at_risk: float = 0.0
    sl_defined_risk: float = 0.0
    unrealized_loss_risk: float = 0.0
    unrealized_profit_at_risk: float = 0.0
    daily_peak_equity: float = 0.0
    current_equity: float = 0.0
    daily_drawdown_pct: float = 0.0
    directional_risk_weighted_exposure: dict[str, float] = field(default_factory=dict)
    directional_concentration_score: int = 0
    strategy_concentration_score: int = 0
    portfolio_risk_score: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SystemRiskSnapshot:
    broker_status: str = "UNKNOWN"
    session_valid: bool = False
    auth_valid: bool = False
    websocket_status: str = "UNKNOWN"
    websocket_connected: bool = False
    websocket_fresh: bool = False
    last_tick_age: Optional[float] = None
    required_symbol_freshness: Optional[float] = None
    market_data_status: str = "UNKNOWN"
    candle_status: str = "UNKNOWN"
    strategy_engine_age: Optional[float] = None
    circuit_breaker_state: str = "UNKNOWN"
    recovery_state: str = "UNKNOWN"
    rest_state: str = "UNKNOWN"
    rest_rate_limited: bool = False
    history_state: str = "UNKNOWN"
    startup_in_progress: bool = False
    startup_phase: str = "UNKNOWN"
    guardian_watchdog_state: str = "UNKNOWN"
    db_health: str = "UNKNOWN"
    system_risk_score: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GlobalAuthorityConfig:
    daily_loss_limit: float = 50000.0
    max_daily_drawdown: float = 35000.0
    max_open_positions: int = 3
    max_directional_concentration: int = 4
    max_portfolio_risk: int = 75
    recovery_verification_passes_required: int = 2
    shadow_mode: bool = True
    action_policy: str = GlobalAuthorityActionPolicy.SHADOW.value

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GlobalAuthorityMachineContext:
    previous_state: str = GlobalAuthorityState.NORMAL.value
    active_state_since: str = ""
    last_transition_at: str = ""
    transition: str = "HOLD"
    transition_reason: str = "normal"
    recovery_verification_passes: int = 0
    recovery_target_state: str = GlobalAuthorityState.NORMAL.value
    last_candidate_state: str = GlobalAuthorityState.NORMAL.value

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GlobalAuthorityDecision:
    timestamp: str
    global_mode: str
    global_state: str
    portfolio_risk_score: int
    system_risk_score: int
    entry_gate: str
    entry_gate_reason: str
    weakest_trade_id: str
    strongest_trade_id: str
    recommended_actions: list[str] = field(default_factory=list)
    automatic_actions: list[str] = field(default_factory=list)
    recovery_required: bool = False
    recovery_reason: str = ""
    data_valid: bool = True
    decision_confidence: int = 0
    shadow_mode: bool = True
    previous_state: str = GlobalAuthorityState.NORMAL.value
    transition: str = "HOLD"
    state_reason: str = "normal"
    verification_required: int = 0
    verification_passes: int = 0
    verification_remaining: int = 0
    priority_rule: str = ""
    would_action: str = ""
    would_reason: str = ""
    actual_action: str = "NONE"
    action_policy: str = GlobalAuthorityActionPolicy.SHADOW.value
    machine_context: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_STRATEGY_PROFILES: dict[str, IndividualAuthorityProfile] = {
    "Momentum": IndividualAuthorityProfile("MOMENTUM", 120, 5, 15, 3, 7.0, 3.0, -12.0, ("health", "decay", "thesis")),
    "Momentum_Burst": IndividualAuthorityProfile("MOMENTUM_BURST", 120, 5, 15, 3, 7.0, 3.0, -12.0, ("health", "decay", "battlefield")),
    "FO_Sniper": IndividualAuthorityProfile("VOLATILITY", 150, 5, 15, 3, 7.0, 4.0, -12.0, ("health", "battlefield", "pe_threat")),
    "Vol_Explosion": IndividualAuthorityProfile("VOLATILITY", 150, 5, 15, 3, 7.0, 4.0, -12.0, ("health", "decay", "battlefield")),
    "Vol_Squeeze": IndividualAuthorityProfile("VOLATILITY", 150, 5, 20, 3, 6.0, 4.0, -12.0, ("health", "decay", "thesis")),
    "EMA_Trend": IndividualAuthorityProfile("TREND", 240, 10, 20, 3, 8.0, 4.0, -14.0, ("health", "thesis", "battlefield")),
    "Ichimoku": IndividualAuthorityProfile("TREND", 240, 10, 20, 3, 8.0, 4.0, -14.0, ("health", "thesis", "battlefield")),
    "BB_Reversion": IndividualAuthorityProfile("MEAN_REVERSION", 180, 10, 20, 3, 6.0, 3.0, -10.0, ("health", "thesis", "pe_threat")),
    "RSI_Divergence": IndividualAuthorityProfile("DIVERGENCE", 180, 10, 20, 3, 6.0, 3.0, -10.0, ("health", "thesis", "battlefield")),
    "Support_Resist": IndividualAuthorityProfile("SUPPORT_RESISTANCE", 180, 10, 20, 3, 6.0, 3.0, -10.0, ("health", "thesis", "battlefield")),
    "Pattern_Rec": IndividualAuthorityProfile("PATTERN", 180, 10, 20, 3, 6.0, 3.0, -10.0, ("health", "thesis", "battlefield")),
    "Mkt_Structure": IndividualAuthorityProfile("STRUCTURE", 210, 10, 20, 3, 7.0, 4.0, -12.0, ("health", "thesis", "battlefield")),
    "Volume_Profile": IndividualAuthorityProfile("STRUCTURE", 210, 10, 20, 3, 7.0, 4.0, -12.0, ("health", "battlefield", "pe_threat")),
}

_DEFAULT_PROFILE = IndividualAuthorityProfile(
    "DEFAULT",
    grace_sec=150,
    authority_eval_interval_sec=5,
    confirmation_window_sec=15,
    confirmation_required=3,
    profit_protection_start_pct=7.0,
    peak_drawdown_trigger_pct=4.0,
    emergency_loss_pct=-12.0,
    critical_metrics=("health", "battlefield", "pe_threat", "decay", "thesis"),
)


def utcnow_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def normalize_individual_mode(value: Any, default: str = IndividualAuthorityMode.INHERIT_GLOBAL.value) -> str:
    if isinstance(value, bool):
        return IndividualAuthorityMode.FULL_AUTHORITY.value if value else IndividualAuthorityMode.ADVISORY.value
    candidate = str(value or default).strip().upper()
    allowed = {item.value for item in IndividualAuthorityMode}
    return candidate if candidate in allowed else default


def normalize_global_mode(value: Any, default: str = GlobalAuthorityMode.SELECTIVE.value) -> str:
    if isinstance(value, bool):
        return GlobalAuthorityMode.FULL.value if value else GlobalAuthorityMode.OFF.value
    candidate = str(value or default).strip().upper()
    allowed = {item.value for item in GlobalAuthorityMode}
    return candidate if candidate in allowed else default


def legacy_global_bool(global_mode: Any) -> bool:
    return normalize_global_mode(global_mode) in {
        GlobalAuthorityMode.FULL.value,
        GlobalAuthorityMode.EMERGENCY.value,
    }


def normalize_global_state(value: Any, default: str = GlobalAuthorityState.NORMAL.value) -> str:
    candidate = str(value or default).strip().upper()
    allowed = {item.value for item in GlobalAuthorityState}
    return candidate if candidate in allowed else default


def migrate_legacy_individual_mode(
    legacy_authority_bool: Any,
    *,
    global_mode: Any = GlobalAuthorityMode.SELECTIVE.value,
    profile: Optional[IndividualAuthorityProfile] = None,
) -> str:
    if legacy_authority_bool is None:
        return IndividualAuthorityMode.INHERIT_GLOBAL.value
    if bool(legacy_authority_bool):
        return IndividualAuthorityMode.FULL_AUTHORITY.value
    mode = normalize_global_mode(global_mode)
    if mode == GlobalAuthorityMode.OFF.value:
        return IndividualAuthorityMode.ADVISORY.value
    if profile and profile.default_mode:
        return profile.default_mode
    return IndividualAuthorityMode.INHERIT_GLOBAL.value


def get_strategy_authority_profile(strategy: str) -> IndividualAuthorityProfile:
    return _STRATEGY_PROFILES.get(str(strategy or "").strip(), _DEFAULT_PROFILE)


def resolve_effective_individual_mode(
    configured_mode: Any,
    global_mode: Any,
    manual_override: Any = None,
    profile: Optional[IndividualAuthorityProfile] = None,
    legacy_authority_bool: Any = None,
    emergency_state: bool = False,
    hard_risk_condition: bool = False,
) -> str:
    mode = normalize_global_mode(global_mode)
    selected: Optional[str] = None
    if manual_override is not None:
        override = normalize_individual_mode(manual_override)
        if override != IndividualAuthorityMode.INHERIT_GLOBAL.value:
            selected = override

    if selected is None:
        configured = normalize_individual_mode(
            configured_mode,
            default=(profile.default_mode if profile else IndividualAuthorityMode.INHERIT_GLOBAL.value),
        )
        if configured != IndividualAuthorityMode.INHERIT_GLOBAL.value:
            selected = configured

    if selected is None and legacy_authority_bool is not None:
        selected = migrate_legacy_individual_mode(
            legacy_authority_bool,
            global_mode=mode,
            profile=profile,
        )

    if selected is None:
        if mode == GlobalAuthorityMode.OFF.value:
            selected = IndividualAuthorityMode.ADVISORY.value
        elif mode == GlobalAuthorityMode.SELECTIVE.value:
            selected = profile.default_mode if profile else IndividualAuthorityMode.PROTECTION_ONLY.value
        elif mode == GlobalAuthorityMode.FULL.value:
            selected = IndividualAuthorityMode.FULL_AUTHORITY.value
        elif mode == GlobalAuthorityMode.EMERGENCY.value:
            selected = IndividualAuthorityMode.PROTECTION_ONLY.value
        else:
            selected = IndividualAuthorityMode.ADVISORY.value

    if hard_risk_condition or emergency_state or mode == GlobalAuthorityMode.EMERGENCY.value:
        if selected == IndividualAuthorityMode.FULL_AUTHORITY.value:
            return IndividualAuthorityMode.FULL_AUTHORITY.value
        return IndividualAuthorityMode.PROTECTION_ONLY.value
    if selected == IndividualAuthorityMode.MANUAL_HOLD.value:
        return IndividualAuthorityMode.MANUAL_HOLD.value
    return selected


def compute_trade_risk_score(analysis: TradeGuardianAnalysis) -> int:
    score = 0.0
    health = analysis.health_score.value if analysis.health_score.valid else None
    survival = analysis.survival_score.value if analysis.survival_score.valid else None
    advantage = analysis.battlefield_advantage.value if analysis.battlefield_advantage.valid else None
    pe_threat = analysis.pe_threat.value if analysis.pe_threat.valid else None
    decay = analysis.decay_score.value if analysis.decay_score.valid else None

    if health is not None:
        score += max(0.0, 100.0 - float(health)) * 0.22
    if survival is not None:
        score += max(0.0, 100.0 - float(survival)) * 0.18
    if analysis.pnl_pct < 0:
        score += min(20.0, abs(float(analysis.pnl_pct)) * 0.8)
    score += min(15.0, max(0.0, float(analysis.drawdown_from_peak_pct)) * 1.6)
    if advantage is not None and float(advantage) < 0:
        score += min(15.0, abs(float(advantage)) * 0.5)
    if pe_threat is not None:
        score += min(15.0, max(0.0, float(pe_threat) - 50.0) * 0.25)
    if decay is not None:
        score += min(12.0, max(0.0, float(decay) - 50.0) * 0.24)
    if not analysis.price_valid:
        score += 10.0
    if analysis.time_below_entry_sec > 0:
        score += min(8.0, analysis.time_below_entry_sec / 120.0)
    return max(0, min(100, int(round(score))))


def _rank_from_score(score: int) -> str:
    if score >= 71:
        return "CRITICAL"
    if score >= 51:
        return "HIGH"
    if score >= 26:
        return "MODERATE"
    return "LOW"


def build_portfolio_risk_snapshot(
    active_alerts: list[dict[str, Any]],
    guardian_items: list[dict[str, Any]],
    pnl_summary: dict[str, Any],
) -> PortfolioRiskSnapshot:
    directional: dict[str, int] = {"CE": 0, "PE": 0}
    strategy_concentration: dict[str, int] = {}
    contract_concentration: dict[str, int] = {}
    capital_used = 0.0
    premium_exposure = 0.0
    capital_at_risk = 0.0
    sl_defined_risk = 0.0
    unrealized_loss_risk = 0.0
    unrealized_profit_at_risk = 0.0
    directional_risk_weighted: dict[str, float] = {"CE": 0.0, "PE": 0.0}
    stale_price_trade_count = 0
    weak_guardian_count = 0
    strong_guardian_count = 0

    guardian_by_contract = {
        str(item.get("contract", "")): item for item in guardian_items or []
    }
    for alert in active_alerts or []:
        contract = str(alert.get("contract", "") or "")
        strategy = str(alert.get("strategy", "") or "UNKNOWN")
        option_type = str(alert.get("option_type", "") or ("CE" if contract.endswith("CE") else "PE" if contract.endswith("PE") else ""))
        directional[option_type] = directional.get(option_type, 0) + 1
        strategy_concentration[strategy] = strategy_concentration.get(strategy, 0) + 1
        contract_concentration[contract] = contract_concentration.get(contract, 0) + 1
        entry = float(alert.get("entry_price", 0.0) or 0.0)
        current = float(alert.get("current_price", entry) or entry)
        qty = int(alert.get("quantity", 0) or 0)
        if not qty:
            qty = int(alert.get("lots", 1) or 1) * int(alert.get("lot_size", 75) or 75)
        capital_used += max(0.0, entry * qty)
        premium_exposure += max(0.0, current * qty)
        active_stop = float(alert.get("trail_stop_loss", alert.get("stop_loss", alert.get("Stop Loss", entry))) or entry)
        trade_risk_capital = max(0.0, abs(entry - active_stop) * qty)
        capital_at_risk += trade_risk_capital
        sl_defined_risk += trade_risk_capital
        directional_risk_weighted[option_type] = directional_risk_weighted.get(option_type, 0.0) + trade_risk_capital
        if current < entry:
            unrealized_loss_risk += abs(current - entry) * qty
        elif current > active_stop:
            unrealized_profit_at_risk += max(0.0, current - active_stop) * qty
        if str(alert.get("price_source", "UNKNOWN")).upper() not in {"WS", "CACHE", "STATE"}:
            stale_price_trade_count += 1
        guardian = guardian_by_contract.get(contract, {})
        health = guardian.get("health")
        if health is not None:
            if float(health) < 40:
                weak_guardian_count += 1
            elif float(health) >= 75:
                strong_guardian_count += 1

    total_open = len(active_alerts or [])
    realized = float((pnl_summary or {}).get("realized_inr", 0.0) or 0.0)
    unrealized = float((pnl_summary or {}).get("unrealized_inr", 0.0) or 0.0)
    daily_pnl = float((pnl_summary or {}).get("total_inr", realized + unrealized) or (realized + unrealized))
    current_equity = float((pnl_summary or {}).get("current_equity", daily_pnl) or daily_pnl)
    daily_peak_equity = float((pnl_summary or {}).get("daily_peak_equity", current_equity) or current_equity)
    daily_peak_equity = max(daily_peak_equity, current_equity)
    daily_drawdown = max(0.0, daily_peak_equity - current_equity)
    daily_drawdown_pct = round((daily_drawdown / daily_peak_equity) * 100.0, 2) if daily_peak_equity > 0 else 0.0
    max_direction = max(directional.values()) if directional else 0
    strategy_peak = max(strategy_concentration.values()) if strategy_concentration else 0

    risk_score = 0
    risk_score += min(25, total_open * 8)
    risk_score += min(20, max_direction * 6)
    risk_score += min(15, strategy_peak * 5)
    risk_score += min(15, weak_guardian_count * 7)
    risk_score += min(10, stale_price_trade_count * 5)
    risk_score += min(20, int(capital_at_risk / 3000.0))
    risk_score += min(10, int(unrealized_loss_risk / 2500.0))
    if daily_pnl < 0:
        risk_score += min(15, int(abs(daily_pnl) / 5000))

    return PortfolioRiskSnapshot(
        total_open_positions=total_open,
        capital_used=round(capital_used, 2),
        total_unrealized_pnl=round(unrealized, 2),
        total_realized_pnl=round(realized, 2),
        daily_pnl=round(daily_pnl, 2),
        daily_drawdown=round(daily_drawdown, 2),
        max_daily_drawdown=round(daily_drawdown, 2),
        daily_peak_equity=round(daily_peak_equity, 2),
        current_equity=round(current_equity, 2),
        daily_drawdown_pct=round(daily_drawdown_pct, 2),
        gross_exposure=round(capital_used, 2),
        directional_exposure=directional,
        ce_exposure=int(directional.get("CE", 0)),
        pe_exposure=int(directional.get("PE", 0)),
        same_direction_count=int(max_direction),
        strategy_concentration=strategy_concentration,
        contract_concentration=contract_concentration,
        correlated_trade_count=int(max_direction),
        weak_guardian_count=int(weak_guardian_count),
        strong_guardian_count=int(strong_guardian_count),
        stale_price_trade_count=int(stale_price_trade_count),
        premium_exposure=round(premium_exposure, 2),
        capital_at_risk=round(capital_at_risk, 2),
        sl_defined_risk=round(sl_defined_risk, 2),
        unrealized_loss_risk=round(unrealized_loss_risk, 2),
        unrealized_profit_at_risk=round(unrealized_profit_at_risk, 2),
        directional_risk_weighted_exposure={key: round(value, 2) for key, value in directional_risk_weighted.items() if value},
        directional_concentration_score=min(100, int(max_direction * 20)),
        strategy_concentration_score=min(100, int(strategy_peak * 20)),
        portfolio_risk_score=max(0, min(100, int(risk_score))),
    )


def build_system_risk_snapshot(
    *,
    broker_status: str,
    websocket_status: str,
    market_data_status: str,
    candle_status: str,
    strategy_engine_age: Optional[float],
    circuit_breaker_state: str,
    recovery_state: str,
    guardian_watchdog_state: str,
    db_health: str,
    last_tick_age: Optional[float] = None,
    required_symbol_freshness: Optional[float] = None,
    session_valid: bool = False,
    auth_valid: bool = False,
    websocket_connected: bool = False,
    websocket_fresh: bool = False,
    rest_state: str = "UNKNOWN",
    rest_rate_limited: bool = False,
    history_state: str = "UNKNOWN",
    startup_in_progress: bool = False,
    startup_phase: str = "UNKNOWN",
    ) -> SystemRiskSnapshot:
    risk = 0
    if str(broker_status).upper() not in {"CONNECTED", "ONLINE", "SUCCESS"}:
        risk += 25
    if str(websocket_status).upper() not in {"LIVE", "CONNECTED"}:
        risk += 20
    if str(market_data_status).upper() in {"STALE", "MISSING"}:
        risk += 20
    elif str(market_data_status).upper() == "DEGRADED":
        risk += 8
    if str(circuit_breaker_state).upper() == "OPEN":
        risk += 20
    if str(recovery_state).upper() in {"LOCKDOWN", "RECOVERY", "RECOVERY_FAILED"}:
        risk += 12
    if strategy_engine_age is not None and float(strategy_engine_age) > 15:
        risk += 8
    if str(db_health).upper() not in {"OK", "HEALTHY"}:
        risk += 5
    return SystemRiskSnapshot(
        broker_status=str(broker_status or "UNKNOWN").upper(),
        session_valid=bool(session_valid),
        auth_valid=bool(auth_valid),
        websocket_status=str(websocket_status or "UNKNOWN").upper(),
        websocket_connected=bool(websocket_connected),
        websocket_fresh=bool(websocket_fresh),
        last_tick_age=last_tick_age,
        required_symbol_freshness=required_symbol_freshness,
        market_data_status=str(market_data_status or "UNKNOWN").upper(),
        candle_status=str(candle_status or "UNKNOWN").upper(),
        strategy_engine_age=strategy_engine_age,
        circuit_breaker_state=str(circuit_breaker_state or "UNKNOWN").upper(),
        recovery_state=str(recovery_state or "UNKNOWN").upper(),
        rest_state=str(rest_state or "UNKNOWN").upper(),
        rest_rate_limited=bool(rest_rate_limited),
        history_state=str(history_state or "UNKNOWN").upper(),
        startup_in_progress=bool(startup_in_progress),
        startup_phase=str(startup_phase or "UNKNOWN").upper(),
        guardian_watchdog_state=str(guardian_watchdog_state or "UNKNOWN").upper(),
        db_health=str(db_health or "UNKNOWN").upper(),
        system_risk_score=max(0, min(100, int(risk))),
    )


def _state_severity(state: str) -> int:
    mapping = {
        GlobalAuthorityState.NORMAL.value: 0,
        GlobalAuthorityState.CAUTION.value: 1,
        GlobalAuthorityState.DEFENSIVE.value: 2,
        GlobalAuthorityState.RECOVERY.value: 3,
        GlobalAuthorityState.LOCKDOWN.value: 4,
    }
    return mapping.get(normalize_global_state(state), 0)


def _system_status_upper(value: Any) -> str:
    return str(value or "UNKNOWN").strip().upper()


def _lockdown_reasons(
    *,
    portfolio: PortfolioRiskSnapshot,
    system: SystemRiskSnapshot,
    cfg: GlobalAuthorityConfig,
) -> list[str]:
    reasons: list[str] = []
    broker_status = _system_status_upper(system.broker_status)
    websocket_status = _system_status_upper(system.websocket_status)
    market_data_status = _system_status_upper(system.market_data_status)
    candle_status = _system_status_upper(system.candle_status)
    circuit_breaker_state = _system_status_upper(system.circuit_breaker_state)
    recovery_state = _system_status_upper(system.recovery_state)
    rest_state = _system_status_upper(system.rest_state)
    history_state = _system_status_upper(system.history_state)
    db_health = _system_status_upper(system.db_health)

    if bool(system.startup_in_progress):
        reasons.append("startup_in_progress")
    if bool(system.rest_rate_limited) or rest_state == "RATE_LIMITED":
        reasons.append("history_warmup_paused")
    elif circuit_breaker_state == "OPEN":
        reasons.append("circuit_breaker_open")
    if not bool(system.session_valid) and not bool(system.auth_valid) and broker_status not in {"UNKNOWN", "NOT_CONNECTED"}:
        reasons.append("session_invalid")
    if broker_status in {"DISCONNECTED", "FAILED", "ERROR", "INVALID", "SESSION_INVALIDATED"} and not bool(system.auth_valid):
        reasons.append("broker_unhealthy")
    if websocket_status in {"DISCONNECTED", "FAILED", "ERROR", "OFFLINE"}:
        reasons.append("websocket_unhealthy")
    if market_data_status in {"STALE", "MISSING", "INVALID", "CORRUPT"}:
        reasons.append("market_data_unhealthy")
    if candle_status in {
        "STALE",
        "BLOCKED_STALE_DATA",
        "FETCH_FAILED",
        "CACHE_PUBLICATION_FAILED",
        "RECOVERY_FAILED",
        "NO_DATA",
        "MISSING",
    }:
        reasons.append("candle_health_unhealthy")
    if history_state in {"PAUSED", "FAILED"} or recovery_state in {"LOCKDOWN", "RECOVERY_FAILED"}:
        reasons.append("recovery_unhealthy")
    if abs(float(portfolio.daily_pnl or 0.0)) >= float(cfg.daily_loss_limit):
        reasons.append("daily_loss_limit")
    if int(system.system_risk_score or 0) >= 70:
        reasons.append("system_risk")
    if db_health not in {"OK", "HEALTHY"}:
        reasons.append("db_health")
    return reasons


def _recovery_verified(system: SystemRiskSnapshot) -> bool:
    broker_status = _system_status_upper(system.broker_status)
    websocket_status = _system_status_upper(system.websocket_status)
    market_data_status = _system_status_upper(system.market_data_status)
    candle_status = _system_status_upper(system.candle_status)
    circuit_breaker_state = _system_status_upper(system.circuit_breaker_state)
    recovery_state = _system_status_upper(system.recovery_state)
    rest_state = _system_status_upper(system.rest_state)
    history_state = _system_status_upper(system.history_state)
    db_health = _system_status_upper(system.db_health)
    return (
        bool(system.session_valid or system.auth_valid)
        and broker_status in {"CONNECTED", "HEALTHY", "OK"}
        and websocket_status in {"LIVE", "CONNECTED", "HEALTHY", "OK"}
        and market_data_status in {"HEALTHY", "DEGRADED"}
        and candle_status not in {
            "STALE",
            "BLOCKED_STALE_DATA",
            "FETCH_FAILED",
            "CACHE_PUBLICATION_FAILED",
            "RECOVERY_FAILED",
            "NO_DATA",
            "MISSING",
        }
        and circuit_breaker_state != "OPEN"
        and rest_state != "RATE_LIMITED"
        and history_state not in {"PAUSED", "FAILED"}
        and recovery_state not in {"LOCKDOWN", "RECOVERY_FAILED"}
        and db_health in {"OK", "HEALTHY"}
    )


def _derive_candidate_global_state(
    *,
    mode: str,
    portfolio: PortfolioRiskSnapshot,
    system: SystemRiskSnapshot,
    cfg: GlobalAuthorityConfig,
) -> tuple[str, list[str], str]:
    lockdown_reasons = _lockdown_reasons(portfolio=portfolio, system=system, cfg=cfg)
    if mode == GlobalAuthorityMode.EMERGENCY.value:
        return GlobalAuthorityState.LOCKDOWN.value, ["manual_emergency_mode"], "manual_emergency_mode"
    if lockdown_reasons:
        return GlobalAuthorityState.LOCKDOWN.value, lockdown_reasons, "hard_system_safety_rule"
    if portfolio.daily_drawdown >= cfg.max_daily_drawdown or portfolio.portfolio_risk_score >= cfg.max_portfolio_risk:
        return GlobalAuthorityState.DEFENSIVE.value, ["portfolio_drawdown"], "portfolio_defensive_rule"
    if portfolio.portfolio_risk_score >= 45 or system.system_risk_score >= 40:
        return GlobalAuthorityState.CAUTION.value, ["rising_risk"], "portfolio_caution_rule"
    return GlobalAuthorityState.NORMAL.value, ["normal"], "normal"


def decide_global_authority(
    *,
    global_mode: Any,
    portfolio: PortfolioRiskSnapshot,
    system: SystemRiskSnapshot,
    ranked_trades: list[dict[str, Any]],
    config: Optional[GlobalAuthorityConfig] = None,
    previous_state: Any = None,
    machine_context: Optional[dict[str, Any]] = None,
) -> GlobalAuthorityDecision:
    cfg = config or GlobalAuthorityConfig()
    mode = normalize_global_mode(global_mode)
    now_ts = utcnow_iso()
    previous = normalize_global_state(previous_state)
    raw_context = machine_context if isinstance(machine_context, dict) else {}
    ctx = GlobalAuthorityMachineContext(
        previous_state=normalize_global_state(raw_context.get("previous_state", previous)),
        active_state_since=str(raw_context.get("active_state_since", "") or ""),
        last_transition_at=str(raw_context.get("last_transition_at", "") or ""),
        transition=str(raw_context.get("transition", "HOLD") or "HOLD"),
        transition_reason=str(raw_context.get("transition_reason", "normal") or "normal"),
        recovery_verification_passes=int(raw_context.get("recovery_verification_passes", 0) or 0),
        recovery_target_state=normalize_global_state(raw_context.get("recovery_target_state", GlobalAuthorityState.NORMAL.value)),
        last_candidate_state=normalize_global_state(raw_context.get("last_candidate_state", previous)),
    )
    state = GlobalAuthorityState.NORMAL.value
    gate = EntryGateState.ALLOW_NEW_ALERTS.value
    reasons: list[str] = []
    recommended: list[str] = []
    auto_actions: list[str] = []
    recovery_required = False
    recovery_reason = ""
    weakest_trade_id = str(ranked_trades[-1]["trade_id"]) if ranked_trades else ""
    strongest_trade_id = str(ranked_trades[0]["trade_id"]) if ranked_trades else ""
    transition = "HOLD"
    state_reason = "normal"
    priority_rule = "normal"
    verification_required = 0
    verification_passes = 0

    candidate_state, candidate_reasons, candidate_priority = _derive_candidate_global_state(
        mode=mode,
        portfolio=portfolio,
        system=system,
        cfg=cfg,
    )

    if mode == GlobalAuthorityMode.OFF.value and candidate_state != GlobalAuthorityState.LOCKDOWN.value:
        candidate_state = GlobalAuthorityState.NORMAL.value
        candidate_reasons = ["global_off"]
        candidate_priority = "global_off"

    state = candidate_state
    reasons = list(candidate_reasons)
    priority_rule = candidate_priority
    state_reason = reasons[0] if reasons else "normal"

    if candidate_state == GlobalAuthorityState.LOCKDOWN.value:
        recovery_required = True
        recovery_reason = "system recovery required"
        recommended.append("Coordinate broker / websocket / cache recovery")
        ctx.recovery_verification_passes = 0
        ctx.recovery_target_state = GlobalAuthorityState.NORMAL.value
    elif previous in {GlobalAuthorityState.LOCKDOWN.value, GlobalAuthorityState.RECOVERY.value}:
        verification_required = max(1, int(cfg.recovery_verification_passes_required or 1))
        verification_passes = int(ctx.recovery_verification_passes or 0)
        healthy_now = _recovery_verified(system)
        if healthy_now:
            verification_passes += 1
            ctx.recovery_verification_passes = verification_passes
            ctx.recovery_target_state = candidate_state
            if verification_passes >= verification_required:
                state = candidate_state
                recovery_required = False
                recovery_reason = ""
                transition = "RECOVERY_VERIFIED"
                state_reason = "recovery_verified"
                reasons = ["recovery_verified"]
            else:
                state = GlobalAuthorityState.RECOVERY.value
                recovery_required = True
                recovery_reason = "awaiting_verified_recovery"
                transition = "RECOVERY_VERIFYING"
                state_reason = "awaiting_verified_recovery"
                reasons = ["awaiting_verified_recovery"]
                recommended.append("Verify price freshness and subscription recovery")
        else:
            state = GlobalAuthorityState.RECOVERY.value
            recovery_required = True
            recovery_reason = "awaiting_recovery_health"
            transition = "ENTER_RECOVERY" if previous != GlobalAuthorityState.RECOVERY.value else "RECOVERY_PENDING"
            state_reason = "awaiting_recovery_health"
            reasons = ["awaiting_recovery_health"]
            ctx.recovery_verification_passes = 0
            ctx.recovery_target_state = candidate_state
            recommended.append("Coordinate broker / websocket / cache recovery")
    else:
        ctx.recovery_verification_passes = 0
        ctx.recovery_target_state = candidate_state

    if state == GlobalAuthorityState.LOCKDOWN.value:
        gate = EntryGateState.BLOCK_NEW_ALERTS.value
        recovery_required = True
        if not recovery_reason:
            recovery_reason = "system recovery required"
    elif state == GlobalAuthorityState.RECOVERY.value:
        gate = EntryGateState.BLOCK_NEW_ALERTS.value
        recovery_required = True
    elif state == GlobalAuthorityState.DEFENSIVE.value:
        gate = EntryGateState.BLOCK_NEW_ALERTS.value
        recommended.append("Protect weakest trade first")
    elif state == GlobalAuthorityState.CAUTION.value:
        gate = EntryGateState.CAUTION_NEW_ALERTS.value
        recommended.append("Prefer protection-only on new trades")

    if previous != state and transition == "HOLD":
        transition = "ESCALATE" if _state_severity(state) > _state_severity(previous) else "DEESCALATE"

    if previous == state and transition == "HOLD":
        transition = "HOLD"

    if portfolio.same_direction_count >= cfg.max_directional_concentration:
        recommended.append("High directional concentration")
    if portfolio.total_open_positions >= cfg.max_open_positions:
        gate = EntryGateState.BLOCK_NEW_ALERTS.value
        reasons.append("max_open_positions")

    if state == GlobalAuthorityState.DEFENSIVE.value and weakest_trade_id:
        auto_actions.append(f"Rank weakest trade first: {weakest_trade_id}")

    confidence = max(30, min(95, 100 - max(portfolio.portfolio_risk_score, system.system_risk_score) // 2))
    would_action = " | ".join(auto_actions) if auto_actions else ""
    would_reason = state_reason
    action_policy = str(getattr(cfg, "action_policy", GlobalAuthorityActionPolicy.SHADOW.value) or GlobalAuthorityActionPolicy.SHADOW.value).upper()
    actual_action = "NONE"
    if auto_actions:
        if action_policy in {GlobalAuthorityActionPolicy.RECOMMENDATION_ONLY.value, GlobalAuthorityActionPolicy.SHADOW.value} or bool(cfg.shadow_mode):
            actual_action = AuthorityAction.NONE_SHADOW.value
        elif action_policy == GlobalAuthorityActionPolicy.APPROVAL_REQUIRED.value:
            actual_action = "AWAIT_APPROVAL"
        else:
            actual_action = "EXECUTE_GLOBAL_ACTIONS"
    if not ctx.active_state_since:
        ctx.active_state_since = now_ts
    if previous != state:
        ctx.active_state_since = now_ts
        ctx.last_transition_at = now_ts
    ctx.previous_state = state
    ctx.transition = transition
    ctx.transition_reason = state_reason
    ctx.last_candidate_state = candidate_state

    return GlobalAuthorityDecision(
        timestamp=now_ts,
        global_mode=mode,
        global_state=state,
        portfolio_risk_score=int(portfolio.portfolio_risk_score),
        system_risk_score=int(system.system_risk_score),
        entry_gate=gate,
        entry_gate_reason=", ".join(reasons) if reasons else "normal",
        weakest_trade_id=weakest_trade_id,
        strongest_trade_id=strongest_trade_id,
        recommended_actions=recommended,
        automatic_actions=auto_actions,
        recovery_required=recovery_required,
        recovery_reason=recovery_reason,
        data_valid=system.market_data_status not in {"MISSING"},
        decision_confidence=int(confidence),
        shadow_mode=bool(cfg.shadow_mode),
        previous_state=previous,
        transition=transition,
        state_reason=state_reason,
        verification_required=verification_required,
        verification_passes=verification_passes if state == GlobalAuthorityState.RECOVERY.value else int(ctx.recovery_verification_passes or 0),
        verification_remaining=max(0, verification_required - (verification_passes if state == GlobalAuthorityState.RECOVERY.value else int(ctx.recovery_verification_passes or 0))),
        priority_rule=priority_rule,
        would_action=would_action,
        would_reason=would_reason,
        actual_action=actual_action,
        action_policy=action_policy,
        machine_context=ctx.to_dict(),
    )


def rank_trade_risk(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ranked = []
    for item in items or []:
        score = int(item.get("risk_score", 0) or 0)
        ranked.append(
            {
                "trade_id": str(item.get("trade_id") or item.get("contract") or ""),
                "contract": str(item.get("contract") or ""),
                "risk_score": score,
                "risk_rank": _rank_from_score(score),
                "pnl_pct": float(item.get("pnl_pct", 0.0) or 0.0),
                "authority_state": str(item.get("authority_state", "UNKNOWN") or "UNKNOWN"),
            }
        )
    ranked.sort(key=lambda row: (row["risk_score"], -row["pnl_pct"]), reverse=False)
    if ranked:
        strong = sorted(ranked, key=lambda row: (row["risk_score"], -row["pnl_pct"]))[0]
        weak = sorted(ranked, key=lambda row: (row["risk_score"], -row["pnl_pct"]), reverse=True)[0]
        ordered = [strong]
        middle = [row for row in ranked if row["trade_id"] not in {strong["trade_id"], weak["trade_id"]}]
        ordered.extend(middle)
        if weak["trade_id"] != strong["trade_id"]:
            ordered.append(weak)
        return ordered
    return ranked
