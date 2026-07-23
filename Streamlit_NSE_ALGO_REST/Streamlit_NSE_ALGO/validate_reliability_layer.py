from __future__ import annotations

import queue
from datetime import datetime, timedelta
from unittest.mock import patch

import pandas as pd

import mobile_state_adapter
from desktop_runtime import (
    assess_active_trade_recovery,
    get_authority_runtime_state,
    record_authority_mode_apply,
    record_authority_mode_request,
)
from trade_guardian import TradeGuardianBot, _derive_guardian_operational_health


def _assert(name: str, condition: bool, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"{name} failed: {detail}")
    print(f"PASS: {name}")


def _sample_candles() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-07-10 09:15:00", periods=40, freq="min"),
            "open": [100.0 + i * 0.1 for i in range(40)],
            "high": [100.4 + i * 0.1 for i in range(40)],
            "low": [99.8 + i * 0.1 for i in range(40)],
            "close": [100.2 + i * 0.1 for i in range(40)],
            "volume": [1000 + i * 5 for i in range(40)],
        }
    )


def _make_bot(*, entry_factors: bool = False) -> tuple[TradeGuardianBot, queue.Queue]:
    action_queue: queue.Queue = queue.Queue()
    bot = TradeGuardianBot(
        contract="NIFTY14JUL2624200PE",
        entry_price=111.50,
        entry_snapshot={"symbol": "NIFTY14JUL2624200PE", "entry_price": 111.50},
        strategy="TEST",
        action_queue=action_queue,
        opposite_contract="NIFTY14JUL2624200CE",
    )
    bot.created_at = datetime.now() - timedelta(seconds=5)
    bot.current_sl = 55.75
    bot._get_live_price = lambda: 111.70
    bot._get_df = lambda _contract: _sample_candles().copy()
    if entry_factors:
        bot._entry_factors_snap = {"entry_bias": "mock"}
    return bot, action_queue


def test_authority_ack_roundtrip() -> None:
    request = record_authority_mode_request(
        scope="INDIVIDUAL",
        requested_mode="PROTECTION_ONLY",
        old_mode="ADVISORY",
        trade_id="TEST123",
        ui_session_id="test-ui",
    )
    applied = record_authority_mode_apply(
        scope="INDIVIDUAL",
        request_id=request["request_id"],
        success=True,
        reason="guardian_applied",
        configured_mode="PROTECTION_ONLY",
        effective_mode="PROTECTION_ONLY",
        trade_id="TEST123",
        guardian_acks=[
            {
                "guardian_id": "TEST123",
                "success": True,
                "effective_mode": "PROTECTION_ONLY",
            }
        ],
    )
    runtime = get_authority_runtime_state()
    individual = ((runtime.get("mode_control", {}) or {}).get("individual", {}) or {}).get("TEST123", {})
    _assert("authority request id persisted", individual.get("request_id") == request["request_id"])
    _assert("authority ack applied", applied.get("ack_status") == "APPLIED")
    _assert("authority effective mode persisted", individual.get("effective_mode") == "PROTECTION_ONLY")


def test_guardian_operational_health_states() -> None:
    degraded = _derive_guardian_operational_health(
        running=True,
        price_stale=True,
        price_age_sec=20.0,
        last_check_age_sec=1.0,
        last_analysis_age_sec=1.0,
        last_authority_eval_age_sec=2.0,
        queue_size=1,
        queue_capacity=200,
        control_ack_status="APPLIED",
    )
    _assert("guardian stale not active", degraded["status"] == "STALE", str(degraded))
    _assert("guardian price freshness false", not degraded["GUARDIAN_PRICE_FRESH"], str(degraded))

    active = _derive_guardian_operational_health(
        running=True,
        price_stale=False,
        price_age_sec=0.5,
        last_check_age_sec=0.8,
        last_analysis_age_sec=0.8,
        last_authority_eval_age_sec=4.0,
        queue_size=3,
        queue_capacity=200,
        control_ack_status="APPLIED",
    )
    _assert("guardian active status", active["status"] == "ACTIVE", str(active))


def test_active_trade_recovery_assessment() -> None:
    failed = assess_active_trade_recovery(
        {
            "subsystems": {
                "broker_session": {"success": True},
                "websocket": {"success": True},
                "candle_sync": {"success": True},
            },
            "contracts": {
                "ABC": {
                    "success": False,
                    "price_fresh": False,
                    "guardian_analysis_fresh": False,
                    "control_ack_healthy": True,
                }
            },
        }
    )
    _assert("recovery fails when open contract stale", not failed["success"], str(failed))

    passed = assess_active_trade_recovery(
        {
            "subsystems": {
                "broker_session": {"success": True},
                "websocket": {"success": True},
                "candle_sync": {"success": True},
            },
            "contracts": {
                "ABC": {
                    "success": True,
                    "price_fresh": True,
                    "guardian_analysis_fresh": True,
                    "control_ack_healthy": True,
                }
            },
        }
    )
    _assert("recovery passes when contract fresh", passed["success"], str(passed))


def test_health_engine_degraded_flag_on_exception() -> None:
    bot, action_queue = _make_bot()

    with patch("market_intelligence.calculate_alert_health", side_effect=RuntimeError("boom")), \
         patch("market_intelligence.calculate_trend_energy", return_value={"energy": 44}), \
         patch("trade_guardian.calculate_market_battlefield", return_value={
             "bull_army": 42,
             "bear_army": 58,
             "advantage": -16,
             "valid": True,
             "reason": "mock",
         }), \
         patch("market_intelligence.calculate_momentum_decay", return_value={
             "decay_score": 18,
             "label": "Healthy",
             "exit_signal": False,
         }), \
         patch("market_intelligence.evaluate_trade_survival", return_value={
             "survival_score": 24.0,
             "action": "EXIT_LOSS",
             "reason": "mock_exit",
             "new_sl": None,
         }):
        bot._check_and_act()

    result_action = action_queue.get_nowait()
    _assert("health engine degraded flag set on exception", bool(getattr(result_action, "health_degraded", False)), str(result_action))
    _assert("health fallback is cautious not comfortable", bot.last_snapshot is not None and int(bot.last_snapshot.health) < 50, str(bot.last_snapshot))


def test_survival_exception_degrades_and_keeps_trade_open() -> None:
    bot, action_queue = _make_bot()
    with patch("market_intelligence.calculate_alert_health", return_value={"health": 52}), \
         patch("market_intelligence.calculate_trend_energy", return_value={"energy": 48}), \
         patch("trade_guardian.calculate_market_battlefield", return_value={
             "bull_army": 45,
             "bear_army": 55,
             "advantage": -10,
             "valid": True,
             "reason": "mock",
         }), \
         patch("market_intelligence.calculate_momentum_decay", return_value={
             "decay_score": 12,
             "label": "Healthy",
             "exit_signal": False,
         }), \
         patch("market_intelligence.evaluate_trade_survival", side_effect=RuntimeError("survival_boom")):
        bot._check_and_act()

    _assert("survival exception no guardian exit queued", action_queue.qsize() == 0, f"queue={action_queue.qsize()}")
    _assert("effective SL remains original on survival failure", abs(float(bot.current_sl) - 55.75) < 0.001, str(bot.current_sl))
    _assert("survival fallback is cautious", bot.last_snapshot is not None and float(bot.last_snapshot.survival) <= 35.0, str(bot.last_snapshot))
    status = bot.get_status()
    _assert("survival invalid flagged", not bool(status.get("survival_valid")), str(status))
    _assert("risk engine degraded flagged", bool(status.get("risk_engine_degraded")), str(status))
    _assert("operational health carries risk degradation", bool((status.get("operational_health", {}) or {}).get("RISK_ENGINE_DEGRADED")), str(status))
    _assert("survival reason tagged", "survival_eval_failed" in str(((status.get("analysis", {}) or {}).get("recommendation_reason", ""))), str(status.get("analysis")))


def test_fresh_price_with_degraded_risk_engine() -> None:
    degraded = _derive_guardian_operational_health(
        running=True,
        price_stale=False,
        price_age_sec=0.5,
        last_check_age_sec=0.8,
        last_analysis_age_sec=0.8,
        last_authority_eval_age_sec=4.0,
        queue_size=0,
        queue_capacity=200,
        control_ack_status="APPLIED",
        risk_engine_healthy=False,
        degraded_metrics=["health_score", "survival_score"],
    )
    _assert("fresh price remains fresh", bool(degraded["GUARDIAN_PRICE_FRESH"]), str(degraded))
    _assert("degraded status with fresh price", degraded["status"] == "DEGRADED", str(degraded))


def test_mobile_payload_preserves_degraded_fields() -> None:
    payload = {
        "alerts": {
            "active": [
                {
                    "contract": "NIFTY14JUL2624200PE",
                    "health_metric": {"display": "35 fallback", "valid": False, "reason": "health_exception"},
                    "survival_metric": {"display": "35 fallback", "valid": False, "reason": "survival_exception"},
                    "guardian_risk_engine_degraded": True,
                    "guardian_degraded_metrics": ["health_score", "survival_score"],
                }
            ]
        }
    }
    with patch.object(mobile_state_adapter, "_status_snapshot", return_value=payload):
        alerts = mobile_state_adapter.get_mobile_active_alerts()
    _assert("mobile payload degraded flag", bool(alerts[0].get("guardian_risk_engine_degraded")), str(alerts))
    _assert("mobile payload degraded metrics", alerts[0].get("guardian_degraded_metrics") == ["health_score", "survival_score"], str(alerts))


def test_normal_success_path_is_healthy() -> None:
    bot, action_queue = _make_bot(entry_factors=True)
    with patch("market_intelligence.calculate_alert_health", return_value={"health": 76}), \
         patch("market_intelligence.calculate_trend_energy", return_value={"energy": 61}), \
         patch("trade_guardian.calculate_market_battlefield", return_value={
             "bull_army": 62,
             "bear_army": 38,
             "advantage": 24,
             "valid": True,
             "reason": "ok",
         }), \
         patch("market_intelligence.calculate_momentum_decay", return_value={
             "decay_score": 10,
             "label": "Healthy",
             "exit_signal": False,
         }), \
         patch("market_intelligence.evaluate_trade_survival", return_value={
             "survival_score": 68.0,
             "action": "MONITOR",
             "reason": "healthy_trade",
             "new_sl": None,
         }), \
         patch("trade_guardian.calculate_thesis_integrity", return_value={
             "should_exit": False,
             "integrity_pct": 88,
             "summary": "intact",
         }):
        bot._check_and_act()

    _assert("healthy path no action queued", action_queue.qsize() == 0, f"queue={action_queue.qsize()}")
    status = bot.get_status()
    _assert("healthy path health valid", bool(status.get("health_valid")), str(status))
    _assert("healthy path survival valid", bool(status.get("survival_valid")), str(status))
    _assert("healthy path risk engine healthy", not bool(status.get("risk_engine_degraded")), str(status))
    _assert("healthy path no degraded metrics", not list(status.get("degraded_metrics", []) or []), str(status))


if __name__ == "__main__":
    test_authority_ack_roundtrip()
    test_guardian_operational_health_states()
    test_active_trade_recovery_assessment()
    test_health_engine_degraded_flag_on_exception()
    test_survival_exception_degrades_and_keeps_trade_open()
    test_fresh_price_with_degraded_risk_engine()
    test_mobile_payload_preserves_degraded_fields()
    test_normal_success_path_is_healthy()
