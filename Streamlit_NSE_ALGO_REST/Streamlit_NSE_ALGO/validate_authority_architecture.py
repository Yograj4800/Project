from __future__ import annotations

import queue
import time

from authority_engine import (
    GlobalAuthorityActionPolicy,
    GlobalAuthorityConfig,
    GlobalAuthorityMode,
    GlobalAuthorityState,
    IndividualAuthorityMode,
    build_portfolio_risk_snapshot,
    build_system_risk_snapshot,
    decide_global_authority,
    get_strategy_authority_profile,
    migrate_legacy_individual_mode,
    resolve_effective_individual_mode,
)
from trade_guardian import TradeGuardianBot


def _make_bot(strategy: str = "Momentum_Burst") -> TradeGuardianBot:
    bot = TradeGuardianBot(
        contract="NIFTY14JUL2624050PE",
        entry_price=170.5,
        entry_snapshot={"Health Score": 70, "Survival Score": 72, "Trend Energy": 58, "PE Threat": 42},
        strategy=strategy,
        action_queue=queue.Queue(),
        lots=1,
        lot_size=75,
        opposite_contract="NIFTY14JUL2624050CE",
    )
    bot.set_authority_configuration(
        configured_mode=IndividualAuthorityMode.FULL_AUTHORITY.value,
        global_mode=GlobalAuthorityMode.SELECTIVE.value,
        shadow_mode=True,
    )
    return bot


def _analysis(bot: TradeGuardianBot, *, advantage=None, battlefield_valid=False, decay_score=40, thesis_exit=False, pnl_pct=0.2):
    return bot._build_guardian_analysis(
        live_price=171.0,
        pnl_pct=pnl_pct,
        health=68,
        health_valid=True,
        health_reason="ok",
        survival=70.0,
        survival_valid=True,
        survival_reason="ok",
        pe_threat=45,
        pe_threat_valid=True,
        pe_threat_reason="ok",
        bull_army=55,
        bear_army=48,
        advantage=advantage,
        battlefield_valid=battlefield_valid,
        battlefield_reason="ok" if battlefield_valid else "missing_opposite_contract",
        decay_score=decay_score,
        decay_valid=True,
        decay_reason="ok",
        decay_label="Healthy",
        decay_exit=False,
        thesis_exit=thesis_exit,
        thesis_valid=True,
        thesis_reason="thesis_exit" if thesis_exit else "ok",
        trend_energy=58,
        trend_energy_valid=True,
        trend_energy_reason="ok",
        reversal_probability=32,
        reversal_probability_valid=True,
        reversal_probability_reason="ok",
        action="HOLD",
        reason="validation",
    )


def test_battlefield_unavailable() -> None:
    bot = _make_bot()
    bot.created_at = bot.created_at.replace(year=bot.created_at.year - 1)
    analysis = _analysis(bot, advantage=None, battlefield_valid=False)
    result = bot._evaluate_authority_exit(
        analysis=analysis,
        health=68,
        health_valid=True,
        survival=70.0,
        survival_valid=True,
        pe_threat=45,
        pe_threat_valid=True,
        advantage=None,
        battlefield_valid=False,
        thesis_exit=False,
        thesis_valid=True,
        decay_score=40,
        decay_label="Healthy",
        decay_exit=False,
        decay_valid=True,
        pnl_pct=0.2,
        live_price=171.0,
    )
    assert result["should_exit"] is False


def test_confirming_then_exit() -> None:
    bot = _make_bot()
    bot.created_at = bot.created_at.replace(year=bot.created_at.year - 1)
    analysis = _analysis(bot, advantage=-15, battlefield_valid=True, pnl_pct=-2.0)
    first = bot._evaluate_authority_exit(
        analysis=analysis,
        health=35,
        health_valid=True,
        survival=40.0,
        survival_valid=True,
        pe_threat=45,
        pe_threat_valid=True,
        advantage=-15,
        battlefield_valid=True,
        thesis_exit=False,
        thesis_valid=True,
        decay_score=40,
        decay_label="Healthy",
        decay_exit=False,
        decay_valid=True,
        pnl_pct=-2.0,
        live_price=165.0,
    )
    assert first["should_exit"] is False
    for _ in range(3):
        bot._authority_bad_since["advantage"] = time.time() - bot.authority_profile.confirmation_window_sec - 1
        later = bot._evaluate_authority_exit(
            analysis=analysis,
            health=35,
            health_valid=True,
            survival=40.0,
            survival_valid=True,
            pe_threat=45,
            pe_threat_valid=True,
            advantage=-15,
            battlefield_valid=True,
            thesis_exit=False,
            thesis_valid=True,
            decay_score=40,
            decay_label="Healthy",
            decay_exit=False,
            decay_valid=True,
            pnl_pct=-2.0,
            live_price=165.0,
        )
    assert later["should_exit"] is True


def test_entry_decay_delta() -> None:
    bot = _make_bot()
    bot.created_at = bot.created_at.replace(year=bot.created_at.year - 1)
    bot._entry_decay_score = 75
    analysis = _analysis(bot, advantage=4, battlefield_valid=True, decay_score=76, pnl_pct=0.2)
    result = bot._evaluate_authority_exit(
        analysis=analysis,
        health=60,
        health_valid=True,
        survival=65.0,
        survival_valid=True,
        pe_threat=45,
        pe_threat_valid=True,
        advantage=4,
        battlefield_valid=True,
        thesis_exit=False,
        thesis_valid=True,
        decay_score=76,
        decay_label="Soft Decay",
        decay_exit=True,
        decay_valid=True,
        pnl_pct=0.2,
        live_price=171.0,
    )
    assert result["should_exit"] is False


def test_profit_protection() -> None:
    bot = _make_bot()
    bot.created_at = bot.created_at.replace(year=bot.created_at.year - 1)
    bot._entry_decay_score = 40
    bot._max_pnl_pct = 15.0
    bot._drawdown_from_peak_pct = 6.0
    analysis = _analysis(bot, advantage=-12, battlefield_valid=True, decay_score=80, pnl_pct=9.0)
    bot._authority_bad_since["health"] = time.time() - bot.authority_profile.confirmation_window_sec - 1
    bot._authority_bad_since["decay"] = time.time() - bot.authority_profile.confirmation_window_sec - 1
    result = bot._evaluate_authority_exit(
        analysis=analysis,
        health=34,
        health_valid=True,
        survival=40.0,
        survival_valid=True,
        pe_threat=60,
        pe_threat_valid=True,
        advantage=-12,
        battlefield_valid=True,
        thesis_exit=False,
        thesis_valid=True,
        decay_score=80,
        decay_label="Critical Decay",
        decay_exit=True,
        decay_valid=True,
        pnl_pct=9.0,
        live_price=186.0,
    )
    assert result["action"] == "PROTECT"


def test_global_authority() -> None:
    active_alerts = [
        {"contract": "A_CE", "option_type": "CE", "strategy": "Momentum", "entry_price": 100, "current_price": 110, "quantity": 75, "price_source": "WS"},
        {"contract": "B_PE", "option_type": "PE", "strategy": "Momentum", "entry_price": 120, "current_price": 100, "quantity": 75, "price_source": "WS"},
        {"contract": "C_PE", "option_type": "PE", "strategy": "Vol_Explosion", "entry_price": 130, "current_price": 125, "quantity": 75, "price_source": "WS"},
    ]
    guardians = [
        {"contract": "A_CE", "health": 90},
        {"contract": "B_PE", "health": 32},
        {"contract": "C_PE", "health": 44},
    ]
    pnl = {"realized_inr": 0.0, "unrealized_inr": -12000.0, "total_inr": -12000.0}
    portfolio = build_portfolio_risk_snapshot(active_alerts, guardians, pnl)
    system = build_system_risk_snapshot(
        broker_status="CONNECTED",
        websocket_status="LIVE",
        market_data_status="HEALTHY",
        candle_status="HEALTHY",
        strategy_engine_age=2.0,
        circuit_breaker_state="CLOSED",
        recovery_state="NORMAL",
        guardian_watchdog_state="RUNNING",
        db_health="OK",
        session_valid=True,
    )
    decision = decide_global_authority(
        global_mode=GlobalAuthorityMode.SELECTIVE.value,
        portfolio=portfolio,
        system=system,
        ranked_trades=[
            {"trade_id": "A_CE", "risk_score": 20, "pnl_pct": 10.0},
            {"trade_id": "B_PE", "risk_score": 82, "pnl_pct": -8.0},
            {"trade_id": "C_PE", "risk_score": 45, "pnl_pct": -2.0},
        ],
    )
    assert decision.global_state in {"CAUTION", "DEFENSIVE"}
    assert decision.entry_gate in {"CAUTION_NEW_ALERTS", "BLOCK_NEW_ALERTS"}


def test_profile_mapping() -> None:
    profile = get_strategy_authority_profile("EMA_Trend")
    assert profile.grace_sec >= 200
    assert profile.authority_eval_interval_sec >= 10
    burst = get_strategy_authority_profile("Momentum_Burst")
    assert burst.confirmation_window_sec <= profile.confirmation_window_sec
    fallback = get_strategy_authority_profile("UNKNOWN_STRATEGY")
    assert fallback.name == "DEFAULT"


def test_individual_mode_precedence() -> None:
    profile = get_strategy_authority_profile("Momentum_Burst")
    assert resolve_effective_individual_mode(
        configured_mode=IndividualAuthorityMode.PROTECTION_ONLY.value,
        global_mode=GlobalAuthorityMode.FULL.value,
        profile=profile,
    ) == IndividualAuthorityMode.PROTECTION_ONLY.value
    assert resolve_effective_individual_mode(
        configured_mode=IndividualAuthorityMode.INHERIT_GLOBAL.value,
        global_mode=GlobalAuthorityMode.FULL.value,
        profile=profile,
    ) == IndividualAuthorityMode.FULL_AUTHORITY.value
    assert resolve_effective_individual_mode(
        configured_mode=IndividualAuthorityMode.ADVISORY.value,
        global_mode=GlobalAuthorityMode.SELECTIVE.value,
        legacy_authority_bool=True,
        profile=profile,
    ) == IndividualAuthorityMode.ADVISORY.value
    assert resolve_effective_individual_mode(
        configured_mode=IndividualAuthorityMode.MANUAL_HOLD.value,
        global_mode=GlobalAuthorityMode.EMERGENCY.value,
        profile=profile,
    ) == IndividualAuthorityMode.PROTECTION_ONLY.value
    assert migrate_legacy_individual_mode(
        True,
        global_mode=GlobalAuthorityMode.SELECTIVE.value,
        profile=profile,
    ) == IndividualAuthorityMode.FULL_AUTHORITY.value


def test_runtime_state_restore() -> None:
    bot = _make_bot("EMA_Trend")
    bot.created_at = bot.created_at.replace(year=bot.created_at.year - 1)
    bot._entry_decay_score = 42
    bot._max_pnl_pct = 11.5
    bot._drawdown_from_peak_pct = 3.2
    bot._time_in_profit_sec = 420.0
    bot._time_below_entry_sec = 30.0
    bot._authority_last_eval_ts = time.time() - 6
    bot._authority_next_eval_ts = time.time() + 4
    bot._authority_confirmation_observation_count = 5
    bot._authority_bad_counts["health"] = 2
    bot._authority_bad_since["health"] = time.time() - 18
    analysis = _analysis(bot, advantage=-12, battlefield_valid=True, decay_score=61, pnl_pct=4.2)
    bot._last_analysis = analysis
    bot._last_individual_decision = {
        "action": "MONITOR",
        "reason": "restored-check",
        "confirmation_state": "MONITORING",
    }
    state = bot.export_authority_runtime_state()

    restored = _make_bot("EMA_Trend")
    restored.restore_authority_runtime_state(state)
    restored.set_authority_configuration(
        configured_mode=state.get("configured_authority_mode"),
        manual_override=state.get("manual_authority_override"),
        global_mode=state.get("global_authority_mode"),
        global_state=state.get("global_authority_state"),
        shadow_mode=state.get("authority_shadow_mode"),
    )

    assert restored._entry_decay_score == 42
    assert abs(restored._max_pnl_pct - 11.5) < 0.001
    assert abs(restored._drawdown_from_peak_pct - 3.2) < 0.001
    assert abs(restored._time_in_profit_sec - 420.0) < 0.001
    assert restored._authority_bad_counts["health"] == 2
    assert restored._authority_bad_since["health"] is not None
    assert restored._authority_confirmation_observation_count == 5
    assert restored._authority_last_eval_ts > 0
    assert restored.authority_profile.name == "TREND"
    status = restored.get_status()
    assert status["configured_authority_mode"] == state.get("configured_authority_mode")
    assert status["individual_authority_decision"]["reason"] == "restored-check"


def test_authority_cadence_scheduler() -> None:
    bot = _make_bot("Momentum_Burst")
    bot._last_individual_decision = {"action": "MONITOR"}
    bot._authority_last_eval_ts = 1000.0
    due_count = 0
    for second in range(1, 21):
        if bot._should_run_authority_evaluation(
            now_ts=1000.0 + second,
            health=34,
            health_valid=True,
            survival=40.0,
            survival_valid=True,
            pe_threat=60,
            pe_threat_valid=True,
            pnl_pct=-2.0,
        ):
            due_count += 1
            bot._authority_last_eval_ts = 1000.0 + second
    assert due_count == 4


def test_daily_peak_drawdown_snapshot() -> None:
    active_alerts = [
        {
            "contract": "NIFTY_A_PE",
            "option_type": "PE",
            "strategy": "Momentum_Burst",
            "entry_price": 100,
            "current_price": 92,
            "quantity": 75,
            "price_source": "WS",
            "stop_loss": 88,
            "trail_stop_loss": 90,
        }
    ]
    guardians = [{"contract": "NIFTY_A_PE", "health": 45}]
    portfolio = build_portfolio_risk_snapshot(
        active_alerts,
        guardians,
        {
            "realized_inr": 5000.0,
            "unrealized_inr": -600.0,
            "total_inr": 4400.0,
            "current_equity": 4400.0,
            "daily_peak_equity": 7000.0,
        },
    )
    assert portfolio.daily_peak_equity == 7000.0
    assert portfolio.daily_drawdown == 2600.0
    assert portfolio.capital_at_risk > 0


def test_portfolio_risk_concentration() -> None:
    active_alerts = [
        {"contract": "NIFTY_A_PE", "option_type": "PE", "strategy": "Momentum_Burst", "entry_price": 100, "current_price": 96, "quantity": 75, "price_source": "WS"},
        {"contract": "NIFTY_B_PE", "option_type": "PE", "strategy": "Momentum_Burst", "entry_price": 105, "current_price": 101, "quantity": 75, "price_source": "WS"},
        {"contract": "NIFTY_C_PE", "option_type": "PE", "strategy": "Momentum_Burst", "entry_price": 110, "current_price": 104, "quantity": 75, "price_source": "DB"},
        {"contract": "NIFTY_D_PE", "option_type": "PE", "strategy": "Momentum_Burst", "entry_price": 115, "current_price": 108, "quantity": 75, "price_source": "STALE"},
        {"contract": "NIFTY_E_PE", "option_type": "PE", "strategy": "Vol_Explosion", "entry_price": 120, "current_price": 111, "quantity": 75, "price_source": "WS"},
    ]
    guardians = [
        {"contract": "NIFTY_A_PE", "health": 82},
        {"contract": "NIFTY_B_PE", "health": 36},
        {"contract": "NIFTY_C_PE", "health": 34},
        {"contract": "NIFTY_D_PE", "health": 78},
        {"contract": "NIFTY_E_PE", "health": 39},
    ]
    pnl = {"realized_inr": -4000.0, "unrealized_inr": -9000.0, "total_inr": -13000.0}
    portfolio = build_portfolio_risk_snapshot(active_alerts, guardians, pnl)
    assert portfolio.total_open_positions == 5
    assert portfolio.pe_exposure == 5
    assert portfolio.ce_exposure == 0
    assert portfolio.same_direction_count == 5
    assert portfolio.directional_concentration_score >= 80
    assert portfolio.strategy_concentration_score >= 80
    assert portfolio.weak_guardian_count >= 3
    assert portfolio.stale_price_trade_count >= 2
    assert portfolio.portfolio_risk_score >= 50


def test_global_state_machine_recovery_verification() -> None:
    portfolio = build_portfolio_risk_snapshot([], [], {"realized_inr": 0.0, "unrealized_inr": 0.0, "total_inr": 0.0})
    lockdown_system = build_system_risk_snapshot(
        broker_status="CONNECTED",
        websocket_status="LIVE",
        market_data_status="STALE",
        candle_status="STALE",
        strategy_engine_age=2.0,
        circuit_breaker_state="OPEN",
        recovery_state="RECOVERY_FAILED",
        guardian_watchdog_state="RUNNING",
        db_health="OK",
        session_valid=True,
    )
    lockdown = decide_global_authority(
        global_mode=GlobalAuthorityMode.SELECTIVE.value,
        portfolio=portfolio,
        system=lockdown_system,
        ranked_trades=[],
    )
    assert lockdown.global_state == GlobalAuthorityState.LOCKDOWN.value
    assert lockdown.recovery_required is True

    healthy_system = build_system_risk_snapshot(
        broker_status="CONNECTED",
        websocket_status="LIVE",
        market_data_status="HEALTHY",
        candle_status="HEALTHY",
        strategy_engine_age=2.0,
        circuit_breaker_state="CLOSED",
        recovery_state="NORMAL",
        guardian_watchdog_state="RUNNING",
        db_health="OK",
        last_tick_age=1.5,
        required_symbol_freshness=5,
        session_valid=True,
    )
    recovering = decide_global_authority(
        global_mode=GlobalAuthorityMode.SELECTIVE.value,
        portfolio=portfolio,
        system=healthy_system,
        ranked_trades=[],
        previous_state=lockdown.global_state,
        machine_context=lockdown.machine_context,
    )
    assert recovering.global_state == GlobalAuthorityState.RECOVERY.value
    assert recovering.transition in {"RECOVERY_VERIFYING", "ENTER_RECOVERY"}
    assert recovering.verification_required >= 1
    assert recovering.verification_passes == 1

    recovered = decide_global_authority(
        global_mode=GlobalAuthorityMode.SELECTIVE.value,
        portfolio=portfolio,
        system=healthy_system,
        ranked_trades=[],
        previous_state=recovering.global_state,
        machine_context=recovering.machine_context,
    )
    assert recovered.global_state == GlobalAuthorityState.NORMAL.value
    assert recovered.transition == "RECOVERY_VERIFIED"


def test_global_mode_off_keeps_hard_lockdown() -> None:
    portfolio = build_portfolio_risk_snapshot([], [], {"realized_inr": 0.0, "unrealized_inr": 0.0, "total_inr": 0.0})
    system = build_system_risk_snapshot(
        broker_status="SESSION_INVALIDATED",
        websocket_status="DISCONNECTED",
        market_data_status="STALE",
        candle_status="STALE",
        strategy_engine_age=30.0,
        circuit_breaker_state="OPEN",
        recovery_state="RECOVERY_FAILED",
        guardian_watchdog_state="RUNNING",
        db_health="OK",
        session_valid=False,
    )
    decision = decide_global_authority(
        global_mode=GlobalAuthorityMode.OFF.value,
        portfolio=portfolio,
        system=system,
        ranked_trades=[],
    )
    assert decision.global_state == GlobalAuthorityState.LOCKDOWN.value
    assert decision.entry_gate == "BLOCK_NEW_ALERTS"


def test_global_entry_gate_levels() -> None:
    healthy_system = build_system_risk_snapshot(
        broker_status="CONNECTED",
        websocket_status="LIVE",
        market_data_status="HEALTHY",
        candle_status="HEALTHY",
        strategy_engine_age=2.0,
        circuit_breaker_state="CLOSED",
        recovery_state="NORMAL",
        guardian_watchdog_state="RUNNING",
        db_health="OK",
        session_valid=True,
    )
    low_risk = build_portfolio_risk_snapshot([], [], {"realized_inr": 0.0, "unrealized_inr": 0.0, "total_inr": 0.0})
    allow = decide_global_authority(
        global_mode=GlobalAuthorityMode.SELECTIVE.value,
        portfolio=low_risk,
        system=healthy_system,
        ranked_trades=[],
    )
    assert allow.entry_gate == "ALLOW_NEW_ALERTS"

    caution_alerts = [
        {"contract": "A_PE", "option_type": "PE", "strategy": "Momentum_Burst", "entry_price": 100, "current_price": 90, "quantity": 75, "price_source": "STALE"},
        {"contract": "B_PE", "option_type": "PE", "strategy": "Momentum_Burst", "entry_price": 100, "current_price": 89, "quantity": 75, "price_source": "DB"},
    ]
    caution_guardians = [
        {"contract": "A_PE", "health": 35},
        {"contract": "B_PE", "health": 38},
    ]
    caution_portfolio = build_portfolio_risk_snapshot(
        caution_alerts,
        caution_guardians,
        {"realized_inr": -4000.0, "unrealized_inr": -6000.0, "total_inr": -10000.0},
    )
    caution = decide_global_authority(
        global_mode=GlobalAuthorityMode.SELECTIVE.value,
        portfolio=caution_portfolio,
        system=healthy_system,
        ranked_trades=[],
    )
    assert caution.entry_gate == "CAUTION_NEW_ALERTS"

    defensive_alerts = [
        {"contract": "A_PE", "option_type": "PE", "strategy": "Momentum_Burst", "entry_price": 100, "current_price": 85, "quantity": 75, "price_source": "WS"},
        {"contract": "B_PE", "option_type": "PE", "strategy": "Momentum_Burst", "entry_price": 100, "current_price": 84, "quantity": 75, "price_source": "WS"},
        {"contract": "C_PE", "option_type": "PE", "strategy": "Momentum_Burst", "entry_price": 100, "current_price": 83, "quantity": 75, "price_source": "WS"},
        {"contract": "D_PE", "option_type": "PE", "strategy": "Momentum_Burst", "entry_price": 100, "current_price": 82, "quantity": 75, "price_source": "WS"},
        {"contract": "E_PE", "option_type": "PE", "strategy": "Momentum_Burst", "entry_price": 100, "current_price": 81, "quantity": 75, "price_source": "WS"},
    ]
    defensive_guardians = [
        {"contract": "A_PE", "health": 35},
        {"contract": "B_PE", "health": 34},
        {"contract": "C_PE", "health": 33},
        {"contract": "D_PE", "health": 36},
        {"contract": "E_PE", "health": 32},
    ]
    defensive_portfolio = build_portfolio_risk_snapshot(
        defensive_alerts,
        defensive_guardians,
        {"realized_inr": -25000.0, "unrealized_inr": -16000.0, "total_inr": -41000.0},
    )
    defensive = decide_global_authority(
        global_mode=GlobalAuthorityMode.SELECTIVE.value,
        portfolio=defensive_portfolio,
        system=healthy_system,
        ranked_trades=[],
    )
    assert defensive.entry_gate == "BLOCK_NEW_ALERTS"


def test_global_shadow_mode_reports_would_action() -> None:
    active_alerts = [
        {"contract": "A_PE", "option_type": "PE", "strategy": "Momentum_Burst", "entry_price": 100, "current_price": 82, "quantity": 75, "price_source": "WS"},
        {"contract": "B_PE", "option_type": "PE", "strategy": "Momentum_Burst", "entry_price": 100, "current_price": 81, "quantity": 75, "price_source": "WS"},
        {"contract": "C_PE", "option_type": "PE", "strategy": "Momentum_Burst", "entry_price": 100, "current_price": 80, "quantity": 75, "price_source": "WS"},
        {"contract": "D_PE", "option_type": "PE", "strategy": "Momentum_Burst", "entry_price": 100, "current_price": 79, "quantity": 75, "price_source": "WS"},
        {"contract": "E_PE", "option_type": "PE", "strategy": "Momentum_Burst", "entry_price": 100, "current_price": 78, "quantity": 75, "price_source": "WS"},
    ]
    guardians = [
        {"contract": "A_PE", "health": 35},
        {"contract": "B_PE", "health": 34},
        {"contract": "C_PE", "health": 33},
        {"contract": "D_PE", "health": 36},
        {"contract": "E_PE", "health": 32},
    ]
    portfolio = build_portfolio_risk_snapshot(
        active_alerts,
        guardians,
        {"realized_inr": -25000.0, "unrealized_inr": -16000.0, "total_inr": -41000.0},
    )
    system = build_system_risk_snapshot(
        broker_status="CONNECTED",
        websocket_status="LIVE",
        market_data_status="HEALTHY",
        candle_status="HEALTHY",
        strategy_engine_age=2.0,
        circuit_breaker_state="CLOSED",
        recovery_state="NORMAL",
        guardian_watchdog_state="RUNNING",
        db_health="OK",
        session_valid=True,
    )
    ranked = [
        {"trade_id": "A_PE", "risk_score": 82, "pnl_pct": -12.0},
        {"trade_id": "B_PE", "risk_score": 79, "pnl_pct": -11.0},
    ]
    shadow = decide_global_authority(
        global_mode=GlobalAuthorityMode.SELECTIVE.value,
        portfolio=portfolio,
        system=system,
        ranked_trades=ranked,
    )
    assert shadow.shadow_mode is True
    assert shadow.would_action != ""
    assert shadow.actual_action == "NONE_SHADOW"

    live_cfg = GlobalAuthorityConfig(shadow_mode=False)
    active = decide_global_authority(
        global_mode=GlobalAuthorityMode.SELECTIVE.value,
        portfolio=portfolio,
        system=system,
        ranked_trades=ranked,
        config=live_cfg,
    )
    assert active.would_action != ""
    assert active.actual_action == "NONE_SHADOW"

    approval_cfg = GlobalAuthorityConfig(shadow_mode=False, action_policy=GlobalAuthorityActionPolicy.APPROVAL_REQUIRED.value)
    approval = decide_global_authority(
        global_mode=GlobalAuthorityMode.SELECTIVE.value,
        portfolio=portfolio,
        system=system,
        ranked_trades=ranked,
        config=approval_cfg,
    )
    assert approval.actual_action == "AWAIT_APPROVAL"

    automatic_cfg = GlobalAuthorityConfig(shadow_mode=False, action_policy=GlobalAuthorityActionPolicy.AUTOMATIC.value)
    automatic = decide_global_authority(
        global_mode=GlobalAuthorityMode.SELECTIVE.value,
        portfolio=portfolio,
        system=system,
        ranked_trades=ranked,
        config=automatic_cfg,
    )
    assert automatic.actual_action == "EXECUTE_GLOBAL_ACTIONS"


def main() -> None:
    tests = [
        test_battlefield_unavailable,
        test_confirming_then_exit,
        test_entry_decay_delta,
        test_profit_protection,
        test_global_authority,
        test_profile_mapping,
        test_individual_mode_precedence,
        test_runtime_state_restore,
        test_authority_cadence_scheduler,
        test_daily_peak_drawdown_snapshot,
        test_portfolio_risk_concentration,
        test_global_state_machine_recovery_verification,
        test_global_mode_off_keeps_hard_lockdown,
        test_global_entry_gate_levels,
        test_global_shadow_mode_reports_would_action,
    ]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")


if __name__ == "__main__":
    main()
