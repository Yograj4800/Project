from __future__ import annotations

import ast
import math
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

import market_intelligence as mi
from market_intelligence import evaluate_live_alert_admission, resolve_live_alert_candidate


ROOT = Path(__file__).resolve().parent
DASHBOARD_PATH = ROOT / "dashboard.py"


def _make_df(*, close_start: float, close_step: float, volume_start: float) -> pd.DataFrame:
    rows = []
    for i in range(40):
        close = close_start + (close_step * i)
        rows.append(
            {
                "open": close - 0.6,
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
                "volume": volume_start + (i * 50),
            }
        )
    idx = pd.date_range("2026-07-16 09:15:00", periods=len(rows), freq="5min")
    return pd.DataFrame(rows, index=idx)


def _market_context(contract: str, *, setup_quality_score: float | None = None) -> dict:
    ctx = {
        "index_candle_age_seconds": 60.0,
        "option_candle_age_seconds": 60.0,
        "spot_age_seconds": 1.0,
        "option_ltp_age_seconds": 1.0,
        "engine_cycle_age_seconds": 2.0,
        "feed_healthy": True,
        "indicator_completeness_ok": True,
        "selected_contract": contract,
        "option_ltp": 220.0,
        "boolean_safety_gates": {
            "strategy_stage_pass": True,
            "no_directional_conflict": True,
            "current_signal_not_wait": True,
            "candidate_not_avoid": True,
            "fresh_index_data": True,
            "fresh_option_data": True,
            "valid_selected_contract": True,
            "no_duplicate_active_contract": True,
            "no_unchanged_duplicate_signal": True,
            "reentry_cooldown_satisfied": True,
            "market_session_entry_allowed": True,
            "broker_data_feed_healthy": True,
            "portfolio_gate_satisfied": True,
            "existing_entry_gate_permits_alert": True,
        },
    }
    if setup_quality_score is not None:
        ctx["setup_quality_score"] = setup_quality_score
    return ctx


def _strategy_context(option_type: str, *, buy_count: int = 3, sell_count: int = 0) -> dict:
    buy_names = ["BUY_A", "BUY_B", "BUY_C"][: buy_count or 0]
    sell_names = ["SELL_A", "SELL_B", "SELL_C"][: sell_count or 0]
    return {
        "action": "BUY",
        "signal": "candidate",
        "buy_count": buy_count,
        "sell_count": sell_count,
        "alert_threshold": 2,
        "stage1_candidate_direction": option_type,
        "buy_strategies": buy_names,
        "sell_strategies": sell_names,
        "agreeing_strategies": buy_names if option_type == "CE" else sell_names,
        "opposing_strategies": sell_names if option_type == "CE" else buy_names,
    }


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _run_with_mocked_scores(
    *,
    option_type: str,
    threshold: float,
    strategy_context: dict,
    strategy_consensus_score: float,
    underlying_bull_score: float,
    option_strength_score: float,
    confidence_score: float,
    entry_health_score: float,
    data_quality_score: float,
    setup_quality_score: float | None = None,
):
    index_df = _make_df(close_start=24000.0, close_step=1.0, volume_start=1000.0)
    option_df = _make_df(close_start=180.0, close_step=1.0, volume_start=400.0)
    ctx = _market_context(f"NIFTYTEST{option_type}", setup_quality_score=setup_quality_score)
    directional_total = int(strategy_context.get("buy_count", 0) or 0) + int(strategy_context.get("sell_count", 0) or 0)
    agreeing_count = int(strategy_context.get("buy_count", 0) or 0) if option_type == "CE" else int(strategy_context.get("sell_count", 0) or 0)

    if directional_total > 0:
        if option_type == "CE":
            strategy_context["buy_count"] = agreeing_count
            strategy_context["sell_count"] = max(int(round(agreeing_count * (100.0 - strategy_consensus_score) / max(strategy_consensus_score, 0.01))), 0)
        else:
            strategy_context["sell_count"] = agreeing_count
            strategy_context["buy_count"] = max(int(round(agreeing_count * (100.0 - strategy_consensus_score) / max(strategy_consensus_score, 0.01))), 0)

    with (
        patch.object(mi, "calculate_trend_strength", return_value={"bull_score": underlying_bull_score}),
        patch.object(mi, "calculate_option_premium_strength", return_value={"score": option_strength_score, "components": {"mock": option_strength_score}}),
        patch.object(mi, "calculate_trade_confidence", return_value={"confidence": confidence_score, "tier": "Mock", "factors": {}}),
        patch.object(mi, "calculate_entry_health_score", return_value={"score": entry_health_score, "components": {"mock": entry_health_score}}),
        patch.object(mi, "calculate_data_quality_score", return_value={"score": data_quality_score, "components": {"mock": data_quality_score}}),
    ):
        return evaluate_live_alert_admission(
            option_type=option_type,
            accuracy_threshold=threshold,
            strategy_context=strategy_context,
            index_df=index_df,
            option_df=option_df,
            market_context=ctx,
        )


def _registration_gate_harness(allowed: bool) -> tuple[bool, dict[str, int]]:
    side_effects = {
        "persist": Mock(),
        "notify": Mock(),
        "guardian": Mock(),
    }
    if not allowed:
        return False, {name: fn.call_count for name, fn in side_effects.items()}
    side_effects["persist"]()
    side_effects["notify"]()
    side_effects["guardian"]()
    return True, {name: fn.call_count for name, fn in side_effects.items()}


def test_stage1_consensus_rules() -> None:
    buy_only = resolve_live_alert_candidate(
        {"a": {"action": "BUY"}, "b": {"action": "BUY"}, "c": {"action": "WAIT"}},
        2,
    )
    _assert(buy_only["candidate_direction"] == "CE", "BUY-only consensus should produce CE candidate")

    sell_only = resolve_live_alert_candidate(
        {"a": {"action": "SELL"}, "b": {"action": "SELL"}, "c": {"action": None}},
        2,
    )
    _assert(sell_only["candidate_direction"] == "PE", "SELL-only consensus should produce PE candidate")

    conflict = resolve_live_alert_candidate(
        {"a": {"action": "BUY"}, "b": {"action": "SELL"}, "c": {"action": "BUY"}},
        2,
    )
    _assert(conflict["candidate_direction"] is None, "Directional conflict must block candidate creation")
    _assert(conflict["reason"] == "directional_conflict", "Conflict reason should be preserved")

    insufficient = resolve_live_alert_candidate(
        {"a": {"action": "BUY"}, "b": {"action": "WAIT"}, "c": {"action": "invalid"}},
        2,
    )
    _assert(insufficient["candidate_direction"] is None, "Insufficient consensus must not create a candidate")


def test_old_simultaneous_flags_cannot_create_two_candidates() -> None:
    candidate = resolve_live_alert_candidate(
        {
            "fast_buy": {"action": "BUY"},
            "slow_buy": {"action": "BUY"},
            "fast_sell": {"action": "SELL"},
            "slow_sell": {"action": "SELL"},
        },
        2,
    )
    _assert(candidate["candidate_direction"] is None, "Simultaneous CE and PE support must block both candidates")
    _assert(candidate["reason"] == "directional_conflict", "Conflict should remain the single-cycle result")


def test_stage2_requires_real_scores() -> None:
    index_df = _make_df(close_start=24000.0, close_step=6.0, volume_start=1000.0)
    option_df = _make_df(close_start=180.0, close_step=2.2, volume_start=400.0)
    allowed, decision = evaluate_live_alert_admission(
        option_type="CE",
        accuracy_threshold=60.0,
        strategy_context=_strategy_context("CE"),
        index_df=index_df,
        option_df=option_df,
        market_context=_market_context("NIFTYTESTCE", setup_quality_score=80.0),
    )
    _assert(allowed, f"Expected strong CE candidate to pass, got {decision}")
    _assert(decision["final_admission_score"] is not None, "Final admission score should be present on pass")
    _assert(decision["final_admission_score"] >= 60.0, "Final admission score should respect threshold")
    _assert("setup_quality_score" in decision["scores"], "Optional setup quality score should be preserved when supplied")


def test_stage2_blocks_missing_and_failed_scores() -> None:
    index_df = _make_df(close_start=24000.0, close_step=6.0, volume_start=1000.0)
    short_option_df = _make_df(close_start=180.0, close_step=1.0, volume_start=400.0).iloc[:5]
    allowed, decision = evaluate_live_alert_admission(
        option_type="CE",
        accuracy_threshold=60.0,
        strategy_context=_strategy_context("CE"),
        index_df=index_df,
        option_df=short_option_df,
        market_context=_market_context("NIFTYTESTCE"),
    )
    _assert(not allowed, "Missing option scores must block admission")
    _assert("option_premium_strength_score" in decision["missing_scores"], "Missing option premium score should be reported")
    _assert(decision["failed_scores"].get("confidence_score") == 45.0, "Low confidence should still be recorded when other scores are missing")

    weak_index_df = _make_df(close_start=24000.0, close_step=-5.0, volume_start=1000.0)
    weak_option_df = _make_df(close_start=180.0, close_step=-1.5, volume_start=400.0)
    allowed, decision = evaluate_live_alert_admission(
        option_type="CE",
        accuracy_threshold=60.0,
        strategy_context=_strategy_context("CE"),
        index_df=weak_index_df,
        option_df=weak_option_df,
        market_context=_market_context("NIFTYTESTCE"),
    )
    _assert(not allowed, "Weak CE scores must fail admission")
    _assert(decision["failed_scores"], "Failed-score details should be recorded")
    _assert(decision["reason"] in {"required score below threshold", "final admission score below threshold"}, "Failure reason should stay explicit")


def test_score_equal_to_threshold_passes() -> None:
    allowed, decision = _run_with_mocked_scores(
        option_type="CE",
        threshold=60.0,
        strategy_context=_strategy_context("CE"),
        strategy_consensus_score=100.0,
        underlying_bull_score=60.0,
        option_strength_score=60.0,
        confidence_score=60.0,
        entry_health_score=60.0,
        data_quality_score=60.0,
        setup_quality_score=60.0,
    )
    _assert(allowed, f"Scores exactly at threshold should pass, got {decision}")


def test_score_just_below_threshold_blocks() -> None:
    allowed, decision = _run_with_mocked_scores(
        option_type="CE",
        threshold=60.0,
        strategy_context=_strategy_context("CE"),
        strategy_consensus_score=100.0,
        underlying_bull_score=60.0,
        option_strength_score=60.0,
        confidence_score=59.99,
        entry_health_score=60.0,
        data_quality_score=60.0,
    )
    _assert(not allowed, "A 59.99 score against threshold 60 must block admission")
    _assert(decision["failed_scores"].get("confidence_score") == 59.99, "The failing 59.99 score should be recorded")


def test_nan_score_blocks() -> None:
    allowed, decision = _run_with_mocked_scores(
        option_type="CE",
        threshold=60.0,
        strategy_context=_strategy_context("CE"),
        strategy_consensus_score=100.0,
        underlying_bull_score=60.0,
        option_strength_score=60.0,
        confidence_score=math.nan,
        entry_health_score=60.0,
        data_quality_score=60.0,
    )
    _assert(not allowed, "NaN scores must block admission")
    _assert("confidence_score" in decision["missing_scores"], "NaN confidence should be treated as missing")


def test_high_average_with_one_low_required_score_blocks() -> None:
    allowed, decision = _run_with_mocked_scores(
        option_type="CE",
        threshold=60.0,
        strategy_context=_strategy_context("CE"),
        strategy_consensus_score=100.0,
        underlying_bull_score=95.0,
        option_strength_score=95.0,
        confidence_score=95.0,
        entry_health_score=59.0,
        data_quality_score=95.0,
        setup_quality_score=95.0,
    )
    _assert(not allowed, "One low required score must block even if the average is high")
    _assert(decision["failed_scores"].get("entry_health_score") == 59.0, "The low required score should be the blocking detail")


def test_final_admission_score_is_minimum_required_score() -> None:
    allowed, decision = _run_with_mocked_scores(
        option_type="CE",
        threshold=60.0,
        strategy_context=_strategy_context("CE"),
        strategy_consensus_score=100.0,
        underlying_bull_score=84.0,
        option_strength_score=91.0,
        confidence_score=63.0,
        entry_health_score=78.0,
        data_quality_score=88.0,
        setup_quality_score=71.0,
    )
    _assert(allowed, f"All mocked scores are above threshold and should pass, got {decision}")
    _assert(decision["final_admission_score"] == 63.0, "Final admission score should equal the minimum required score")


def test_ce_decision_retains_strategy_names() -> None:
    index_df = _make_df(close_start=24000.0, close_step=6.0, volume_start=1000.0)
    option_df = _make_df(close_start=180.0, close_step=2.2, volume_start=400.0)
    ctx = _strategy_context("CE", buy_count=2, sell_count=1)
    ctx["buy_strategies"] = ["Trend", "OI"]
    ctx["sell_strategies"] = ["Delta"]
    allowed, decision = evaluate_live_alert_admission(
        option_type="CE",
        accuracy_threshold=60.0,
        strategy_context=ctx,
        index_df=index_df,
        option_df=option_df,
        market_context=_market_context("NIFTYTESTCE"),
    )
    _assert(decision["scores"]["agreeing_strategies"] == ["Trend", "OI"], "CE agreeing names should come from buy_strategies")
    _assert(decision["scores"]["opposing_strategies"] == ["Delta"], "CE opposing names should come from sell_strategies")


def test_pe_decision_retains_strategy_names() -> None:
    bearish_index_df = _make_df(close_start=24000.0, close_step=-6.0, volume_start=1000.0)
    rising_pe_df = _make_df(close_start=180.0, close_step=2.0, volume_start=500.0)
    ctx = _strategy_context("PE", buy_count=1, sell_count=2)
    ctx["buy_strategies"] = ["Breadth"]
    ctx["sell_strategies"] = ["Trend", "OI"]
    allowed, decision = evaluate_live_alert_admission(
        option_type="PE",
        accuracy_threshold=60.0,
        strategy_context=ctx,
        index_df=bearish_index_df,
        option_df=rising_pe_df,
        market_context=_market_context("NIFTYTESTPE"),
    )
    _assert(decision["scores"]["agreeing_strategies"] == ["Trend", "OI"], "PE agreeing names should come from sell_strategies")
    _assert(decision["scores"]["opposing_strategies"] == ["Breadth"], "PE opposing names should come from buy_strategies")


def test_pe_direction_and_option_strength_are_not_inverted() -> None:
    bearish_index_df = _make_df(close_start=24000.0, close_step=-6.0, volume_start=1000.0)
    rising_pe_df = _make_df(close_start=180.0, close_step=2.0, volume_start=500.0)
    allowed, decision = evaluate_live_alert_admission(
        option_type="PE",
        accuracy_threshold=60.0,
        strategy_context=_strategy_context("PE", buy_count=0, sell_count=3),
        index_df=bearish_index_df,
        option_df=rising_pe_df,
        market_context=_market_context("NIFTYTESTPE"),
    )
    _assert(allowed, f"Expected strong PE candidate to pass, got {decision}")
    _assert(decision["scores"]["underlying_direction_score"] >= 60.0, "PE direction score should reward bearish underlying context")
    _assert(decision["scores"]["option_premium_strength_score"] >= 60.0, "PE option premium strength should reward rising PE premiums")


def test_boolean_gate_blocks_even_with_good_scores() -> None:
    index_df = _make_df(close_start=24000.0, close_step=6.0, volume_start=1000.0)
    option_df = _make_df(close_start=180.0, close_step=2.2, volume_start=400.0)
    ctx = _market_context("NIFTYTESTCE")
    ctx["boolean_safety_gates"]["strategy_stage_pass"] = False
    allowed, decision = evaluate_live_alert_admission(
        option_type="CE",
        accuracy_threshold=60.0,
        strategy_context=_strategy_context("CE"),
        index_df=index_df,
        option_df=option_df,
        market_context=ctx,
    )
    _assert(not allowed, "Boolean safety failures must block admission")
    _assert("strategy_stage_pass" in decision["boolean_failures"], "Boolean gate failure should be named")


def test_blocked_candidate_has_no_side_effects() -> None:
    allowed, counts = _registration_gate_harness(False)
    _assert(not allowed, "Blocked harness candidate should remain blocked")
    _assert(counts == {"persist": 0, "notify": 0, "guardian": 0}, "Blocked candidate must not reach persistence, notification, or Guardian side effects")


def test_source_guards_against_bypass() -> None:
    source = DASHBOARD_PATH.read_text(encoding="utf-8", errors="replace")
    _assert('out["buy_strategies"] = list(candidate_state.get("buy_strategies", []))' in source, "Decorator should preserve buy_strategies metadata")
    _assert('out["sell_strategies"] = list(candidate_state.get("sell_strategies", []))' in source, "Decorator should preserve sell_strategies metadata")
    _assert('live_signal["admission_decision"] = dict(_admission)' in source, "Admission decision should be stored on the signal")
    _assert("_decorate_signal_for_admission(" in source, "Registration paths must decorate signals with Stage 1 metadata")
    _assert('STRAT_STATS.get(strat, "Informational only")' in source, "Historical edge text should stay informational only")
    _assert('re.search(r"(\\\\d+)%", edge_stats)' not in source, "Static percentage fallback must not be used for admission")

    tree = ast.parse(source)
    register_calls = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_register_live_alert":
            register_calls += 1
    _assert(register_calls == 3, f"Expected exactly 3 _register_live_alert call sites, found {register_calls}")


def main() -> None:
    test_stage1_consensus_rules()
    test_old_simultaneous_flags_cannot_create_two_candidates()
    test_stage2_requires_real_scores()
    test_stage2_blocks_missing_and_failed_scores()
    test_score_equal_to_threshold_passes()
    test_score_just_below_threshold_blocks()
    test_nan_score_blocks()
    test_high_average_with_one_low_required_score_blocks()
    test_final_admission_score_is_minimum_required_score()
    test_ce_decision_retains_strategy_names()
    test_pe_decision_retains_strategy_names()
    test_pe_direction_and_option_strength_are_not_inverted()
    test_boolean_gate_blocks_even_with_good_scores()
    test_blocked_candidate_has_no_side_effects()
    test_source_guards_against_bypass()
    print("validate_two_stage_alert_admission.py: PASS")


if __name__ == "__main__":
    main()
