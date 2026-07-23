from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import api_helper
import market_intelligence as mi


ROOT = Path(__file__).resolve().parent
TMP_ROOT = ROOT / "runtime" / "validator_tmp"


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _workspace_db_path(name: str) -> Path:
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    db_path = TMP_ROOT / name
    if db_path.exists():
        db_path.unlink()
    return db_path


def _predictive_dict(decision: str) -> dict:
    result = mi.PredictiveAdmissionResult(
        candidate_side="CE",
        candidate_symbol="NIFTY24JUL24200CE",
        candidate_timestamp="2026-07-17T10:00:00",
        stage1_pass=True,
        buy_vote_count=2,
        sell_vote_count=0,
        user_threshold=2,
        effective_threshold=2,
        threshold=2,
        agreeing_strategies=["EMA_Trend", "Vol_Explosion"],
        opposing_strategies=[],
        agreeing_families=["Trend", "Breakout/Volatility"],
        strategy_consensus_score=62.0,
        underlying_direction_score=68.0,
        option_premium_strength_score=72.0,
        confidence_score=60.0,
        entry_health_score=71.0,
        data_quality_score=93.0,
        option_suitability_score=64.0,
        base_predictive_score=67.44,
        final_predictive_score=67.44,
        required_predictive_score=66.0,
        decision=decision,
        reason="mock",
        profile=mi.PREDICTIVE_PROFILE_BALANCED,
        shadow_mode=True,
    )
    return result.to_dict()


def test_shadow_mode_preserves_current_decision() -> None:
    with (
        patch.object(mi, "evaluate_live_alert_admission", return_value=(False, {"reason": "current_block"})),
        patch.object(mi, "evaluate_predictive_alert_admission", return_value=mi.PredictiveAdmissionResult(**_predictive_dict("ALLOW"))),
    ):
        pipeline = mi.evaluate_alert_admission_pipeline(
            option_type="CE",
            accuracy_threshold=60.0,
            strategy_context={},
            index_df=None,
            option_df=None,
            market_context={},
            mode=mi.ALERT_ADMISSION_MODE_PREDICTIVE_V2_SHADOW,
            profile=mi.PREDICTIVE_PROFILE_BALANCED,
        )
    _assert(not pipeline["effective_allowed"], "Shadow mode must preserve the current live decision")
    _assert(pipeline["comparison"] == "CURRENT_BLOCK_V2_ALLOW", "Shadow comparison should record CURRENT_BLOCK_V2_ALLOW")
    _assert(bool(pipeline["predictive_result"]), "Predictive result should still be persisted in shadow mode")


def test_comparison_matrix() -> None:
    combos = [
        (True, "ALLOW", "BOTH_ALLOW"),
        (True, "BLOCK", "CURRENT_ALLOW_V2_BLOCK"),
        (False, "ALLOW", "CURRENT_BLOCK_V2_ALLOW"),
        (False, "BLOCK", "BOTH_BLOCK"),
    ]
    for current_allowed, predictive_decision, expected in combos:
        with (
            patch.object(mi, "evaluate_live_alert_admission", return_value=(current_allowed, {"reason": "current"})),
            patch.object(mi, "evaluate_predictive_alert_admission", return_value=mi.PredictiveAdmissionResult(**_predictive_dict(predictive_decision))),
        ):
            pipeline = mi.evaluate_alert_admission_pipeline(
                option_type="CE",
                accuracy_threshold=60.0,
                strategy_context={},
                index_df=None,
                option_df=None,
                market_context={},
                mode=mi.ALERT_ADMISSION_MODE_PREDICTIVE_V2_SHADOW,
                profile=mi.PREDICTIVE_PROFILE_BALANCED,
            )
        _assert(pipeline["comparison"] == expected, f"Expected comparison {expected}, got {pipeline['comparison']}")


def test_audit_deduplication_and_registration_link() -> None:
    db_path = _workspace_db_path("predictive_shadow_audit.sqlite")
    with patch.object(api_helper, "DB_FILE", str(db_path)):
        record = {
            "candidate_id": "cand-1",
            "dedupe_key": "same-key",
            "timestamp": "2026-07-17T10:00:00",
            "market_date": "2026-07-17",
            "symbol": "NIFTY 50",
            "side": "CE",
            "contract": "NIFTY24JUL24200CE",
            "profile": "BALANCED",
            "mode": "PREDICTIVE_V2_SHADOW",
            "current_decision": "BLOCK",
            "v2_decision": "ALLOW",
            "comparison": "CURRENT_BLOCK_V2_ALLOW",
            "buy_count": 2,
            "sell_count": 0,
            "threshold_value": 2,
            "agreeing_strategies": ["EMA_Trend", "Vol_Explosion"],
            "opposing_strategies": [],
            "agreeing_families": ["Trend", "Breakout/Volatility"],
            "scores": {"predictive": {"final": 67.4}},
            "sub_scores": {"strategy_consensus": {"raw_vote_count": 2}},
            "bonuses": {"confirmed_volume_explosion": 5.0},
            "penalties": {},
            "base_score": 62.4,
            "final_score": 67.4,
            "required_score": 66.0,
            "weakest_component": "strategy_consensus_score",
            "failure_reasons": {"v2_reason": "mock"},
            "spot_price_at_candidate": 24200.0,
            "option_price_at_candidate": 220.0,
            "current_reason": "current_block",
            "v2_reason": "mock",
            "registered_alert_id": "",
        }
        api_helper.save_alert_candidate_audit(record)
        api_helper.save_alert_candidate_audit(record)

        changed = dict(record)
        changed["candidate_id"] = "cand-2"
        changed["dedupe_key"] = "next-key"
        changed["timestamp"] = "2026-07-17T10:05:00"
        changed["registered_alert_id"] = "ALERT-123"
        api_helper.save_alert_candidate_audit(changed)

        conn = sqlite3.connect(str(db_path))
        try:
            rows = conn.execute(
                "SELECT candidate_id, repeat_count, registered_alert_id FROM alert_candidate_audit ORDER BY timestamp"
            ).fetchall()
        finally:
            conn.close()
    _assert(len(rows) == 2, f"Expected 2 audit rows after one dedupe collision and one new candidate, got {len(rows)}")
    _assert(rows[0][1] == 2, f"Repeat count should increment for unchanged shadow candidate, got {rows[0][1]}")
    _assert(rows[1][2] == "ALERT-123", "Registered candidate should retain its alert ID linkage")


def test_reconcile_runs_without_blocking() -> None:
    db_path = _workspace_db_path("predictive_shadow_reconcile.sqlite")
    with patch.object(api_helper, "DB_FILE", str(db_path)):
        api_helper.save_alert_candidate_audit(
            {
                "candidate_id": "cand-3",
                "dedupe_key": "cand-3",
                "timestamp": "2026-07-17T10:10:00",
                "market_date": "2026-07-17",
                "symbol": "NIFTY 50",
                "side": "CE",
                "contract": "NIFTY24JUL24200CE",
                "profile": "BALANCED",
                "mode": "PREDICTIVE_V2_SHADOW",
                "current_decision": "ALLOW",
                "v2_decision": "ALLOW",
                "comparison": "BOTH_ALLOW",
                "buy_count": 3,
                "sell_count": 0,
                "threshold_value": 2,
                "agreeing_strategies": ["EMA_Trend", "Vol_Explosion", "Momentum"],
                "opposing_strategies": [],
                "agreeing_families": ["Trend", "Breakout/Volatility", "Momentum"],
                "scores": {},
                "sub_scores": {},
                "bonuses": {},
                "penalties": {},
                "base_score": 68.0,
                "final_score": 68.0,
                "required_score": 66.0,
                "weakest_component": "confidence_score",
                "failure_reasons": {},
                "spot_price_at_candidate": 24230.0,
                "option_price_at_candidate": 228.0,
                "current_reason": "allow",
                "v2_reason": "allow",
                "registered_alert_id": "",
            }
        )
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS trade_history (
                    contract TEXT,
                    pnl REAL,
                    exit_reason TEXT,
                    alert_uuid TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO trade_history (contract, pnl, exit_reason, alert_uuid) VALUES (?, ?, ?, ?)",
                ("NIFTY24JUL24200CE", 1250.0, "Guardian Exit", "ALERT-777"),
            )
            conn.commit()
        finally:
            conn.close()
        api_helper.reconcile_alert_candidate_outcomes(limit=10)


def main() -> None:
    test_shadow_mode_preserves_current_decision()
    test_comparison_matrix()
    test_audit_deduplication_and_registration_link()
    test_reconcile_runs_without_blocking()
    print("validate_predictive_admission_shadow.py: PASS")


if __name__ == "__main__":
    main()
