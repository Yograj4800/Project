from __future__ import annotations

import math
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import market_intelligence as mi


ROOT = Path(__file__).resolve().parent
MARKET_INTELLIGENCE_PATH = ROOT / "market_intelligence.py"
DASHBOARD_PATH = ROOT / "dashboard.py"


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _make_df(*, close_start: float, close_step: float, volume_start: float, periods: int = 50) -> pd.DataFrame:
    rows = []
    for i in range(periods):
        close = close_start + (close_step * i)
        rows.append(
            {
                "open": close - 0.8,
                "high": close + 1.4,
                "low": close - 1.2,
                "close": close,
                "volume": volume_start + (i * 40),
            }
        )
    idx = pd.date_range("2026-07-17 09:15:00", periods=periods, freq="5min")
    return pd.DataFrame(rows, index=idx)


def _market_context(contract: str, *, near_close: bool = False, first_hour: bool = False, wide_spread: bool = False) -> dict:
    return {
        "index_candle_age_seconds": 60.0,
        "option_candle_age_seconds": 60.0,
        "spot_age_seconds": 1.0,
        "option_ltp_age_seconds": 1.0,
        "engine_cycle_age_seconds": 2.0,
        "feed_healthy": True,
        "indicator_completeness_ok": True,
        "selected_contract": contract,
        "option_ltp": 220.0,
        "days_to_expiry": 5,
        "candidate_timestamp": "2026-07-17T10:00:00",
        "first_hour_risk": first_hour,
        "near_market_close": near_close,
        "wide_spread": wide_spread,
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


def _strategy_context(option_type: str, *, buy_count: int, sell_count: int, threshold: int = 2, agreeing: list[str] | None = None, opposing: list[str] | None = None) -> dict:
    buy_seed = agreeing if option_type == "CE" else opposing
    sell_seed = agreeing if option_type == "PE" else opposing
    buy_names = list(buy_seed or []) or ["EMA_Trend", "Vol_Explosion", "Momentum"][:buy_count]
    sell_names = list(sell_seed or []) or ["Support_Resist", "Pattern_Rec", "RSI_Divergence"][:sell_count]
    return {
        "action": "BUY",
        "signal": "candidate",
        "buy_count": buy_count,
        "sell_count": sell_count,
        "alert_threshold": threshold,
        "stage1_candidate_direction": option_type if ((option_type == "CE" and sell_count == 0 and buy_count >= threshold) or (option_type == "PE" and buy_count == 0 and sell_count >= threshold)) else None,
        "buy_strategies": buy_names,
        "sell_strategies": sell_names,
        "agreeing_strategies": buy_names if option_type == "CE" else sell_names,
        "opposing_strategies": sell_names if option_type == "CE" else buy_names,
        "fast_source": "",
        "fast_signal": "",
    }


def _run_predictive(*, option_type: str, strategy_context: dict, index_df: pd.DataFrame, option_df: pd.DataFrame, market_context: dict, mode: str = mi.ALERT_ADMISSION_MODE_PREDICTIVE_V2_ACTIVE, profile: str = mi.PREDICTIVE_PROFILE_BALANCED):
    with patch.object(mi, "calculate_vwap", side_effect=lambda df: {"vwap": float(pd.to_numeric(df["close"], errors="coerce").iloc[-1])}):
        return mi.evaluate_predictive_alert_admission(
            option_type=option_type,
            strategy_context=strategy_context,
            index_df=index_df,
            option_df=option_df,
            market_context=market_context,
            mode=mode,
            profile=profile,
        )


def test_scores_are_bounded() -> None:
    result = _run_predictive(
        option_type="CE",
        strategy_context=_strategy_context("CE", buy_count=3, sell_count=0),
        index_df=_make_df(close_start=24000.0, close_step=5.0, volume_start=1000.0),
        option_df=_make_df(close_start=180.0, close_step=2.4, volume_start=600.0),
        market_context=_market_context("NIFTY24JUL24200CE"),
    )
    for field in (
        "strategy_consensus_score",
        "underlying_direction_score",
        "option_premium_strength_score",
        "confidence_score",
        "entry_health_score",
        "data_quality_score",
        "option_suitability_score",
    ):
        value = getattr(result, field)
        _assert(value is None or 0.0 <= float(value) <= 100.0, f"{field} should remain within 0-100, got {value}")


def test_nan_and_missing_fail_closed() -> None:
    with patch.object(mi, "_evaluate_option_suitability", return_value={"score": math.nan, "status": "AVAILABLE", "components": {}, "greeks": {}}):
        result = _run_predictive(
            option_type="CE",
            strategy_context=_strategy_context("CE", buy_count=3, sell_count=0),
            index_df=_make_df(close_start=24000.0, close_step=5.0, volume_start=1000.0),
            option_df=_make_df(close_start=180.0, close_step=2.4, volume_start=600.0),
            market_context=_market_context("NIFTY24JUL24200CE"),
        )
        _assert(result.decision == "BLOCK", "NaN suitability should fail closed")
        _assert("option_suitability_score" in result.missing_inputs, "NaN suitability should be recorded as missing")

    with patch.object(mi, "_evaluate_option_suitability", return_value={"score": None, "status": "UNAVAILABLE", "reason": "missing greeks", "components": {}, "greeks": {}}):
        result = _run_predictive(
            option_type="CE",
            strategy_context=_strategy_context("CE", buy_count=3, sell_count=0),
            index_df=_make_df(close_start=24000.0, close_step=5.0, volume_start=1000.0),
            option_df=_make_df(close_start=180.0, close_step=2.4, volume_start=600.0),
            market_context=_market_context("NIFTY24JUL24200CE"),
        )
        _assert(result.decision == "BLOCK", "Missing suitability should fail closed")
        _assert(result.sub_scores["option_suitability"]["status"] == "UNAVAILABLE", "Missing Greeks should be surfaced clearly")


def test_stage1_rules() -> None:
    strong = _run_predictive(
        option_type="CE",
        strategy_context=_strategy_context("CE", buy_count=2, sell_count=0),
        index_df=_make_df(close_start=24000.0, close_step=4.0, volume_start=900.0),
        option_df=_make_df(close_start=160.0, close_step=2.0, volume_start=500.0),
        market_context=_market_context("NIFTY24JUL24200CE"),
    )
    _assert(strong.stage1_pass, "Threshold 2 with 2 BUY and 0 SELL should pass Stage 1")

    conflict = _run_predictive(
        option_type="CE",
        strategy_context=_strategy_context("CE", buy_count=2, sell_count=1),
        index_df=_make_df(close_start=24000.0, close_step=4.0, volume_start=900.0),
        option_df=_make_df(close_start=160.0, close_step=2.0, volume_start=500.0),
        market_context=_market_context("NIFTY24JUL24200CE"),
    )
    _assert(not conflict.stage1_pass and conflict.reason == "stage1_block", "2 BUY and 1 SELL should block Stage 1")

    low_votes = _run_predictive(
        option_type="CE",
        strategy_context=_strategy_context("CE", buy_count=2, sell_count=0, threshold=3),
        index_df=_make_df(close_start=24000.0, close_step=4.0, volume_start=900.0),
        option_df=_make_df(close_start=160.0, close_step=2.0, volume_start=500.0),
        market_context=_market_context("NIFTY24JUL24200CE"),
    )
    _assert(not low_votes.stage1_pass, "Threshold 3 with only 2 votes should block Stage 1")


def test_direction_semantics_and_rising_pe_premium() -> None:
    bullish = _run_predictive(
        option_type="CE",
        strategy_context=_strategy_context("CE", buy_count=3, sell_count=0),
        index_df=_make_df(close_start=24000.0, close_step=6.0, volume_start=1000.0),
        option_df=_make_df(close_start=180.0, close_step=2.6, volume_start=550.0),
        market_context=_market_context("NIFTY24JUL24200CE"),
    )
    bearish = _run_predictive(
        option_type="PE",
        strategy_context=_strategy_context("PE", buy_count=0, sell_count=3),
        index_df=_make_df(close_start=24000.0, close_step=-6.0, volume_start=1000.0),
        option_df=_make_df(close_start=180.0, close_step=2.6, volume_start=550.0),
        market_context=_market_context("NIFTY24JUL24200PE"),
    )
    _assert((bullish.underlying_direction_score or 0) >= 58.0, "Bullish CE context should lift CE direction score")
    _assert((bearish.underlying_direction_score or 0) >= 58.0, "Bearish PE context should lift PE direction score")
    _assert((bearish.option_premium_strength_score or 0) >= 55.0, "Rising bought PE premium should be treated as positive")


def test_family_diversity_changes_consensus() -> None:
    same_family = _run_predictive(
        option_type="CE",
        strategy_context=_strategy_context("CE", buy_count=2, sell_count=0, agreeing=["EMA_Trend", "Ichimoku"]),
        index_df=_make_df(close_start=24000.0, close_step=5.0, volume_start=900.0),
        option_df=_make_df(close_start=180.0, close_step=2.0, volume_start=500.0),
        market_context=_market_context("NIFTY24JUL24200CE"),
    )
    diverse = _run_predictive(
        option_type="CE",
        strategy_context=_strategy_context("CE", buy_count=2, sell_count=0, agreeing=["EMA_Trend", "Vol_Explosion"]),
        index_df=_make_df(close_start=24000.0, close_step=5.0, volume_start=900.0),
        option_df=_make_df(close_start=180.0, close_step=2.0, volume_start=500.0),
        market_context=_market_context("NIFTY24JUL24200CE"),
    )
    _assert((diverse.strategy_consensus_score or 0) > (same_family.strategy_consensus_score or 0), "Diverse families should score above duplicate same-family confirmations")


def test_weighted_formula_and_floor_enforcement() -> None:
    weighted = mi._weighted_predictive_score(
        {
            "strategy_consensus_score": 60.0,
            "underlying_direction_score": 70.0,
            "option_premium_strength_score": 80.0,
            "confidence_score": 55.0,
            "entry_health_score": 75.0,
            "data_quality_score": 90.0,
            "option_suitability_score": 65.0,
        }
    )
    _assert(weighted == 72.7, f"Weighted formula should match exact configuration, got {weighted}")

    with (
        patch.object(mi, "_evaluate_underlying_direction", return_value={"score": 88.0, "components": {}, "structure": {}, "volume": {}}),
        patch.object(mi, "_evaluate_option_premium_strength", return_value={"score": 87.0, "components": {}, "volume": {}, "penalties": {}}),
        patch.object(mi, "_evaluate_confidence_v2", return_value={"score": 84.0, "components": {}}),
        patch.object(mi, "_evaluate_entry_health_v2", return_value={"score": 90.0, "components": {}, "penalties": {}}),
        patch.object(mi, "_evaluate_data_quality_v2", return_value={"score": 84.0, "components": {}, "missing": []}),
        patch.object(mi, "_evaluate_option_suitability", return_value={"score": 82.0, "status": "AVAILABLE", "components": {}, "greeks": {}, "penalties": {}}),
    ):
        result = _run_predictive(
            option_type="CE",
            strategy_context=_strategy_context("CE", buy_count=3, sell_count=0),
            index_df=_make_df(close_start=24000.0, close_step=4.0, volume_start=900.0),
            option_df=_make_df(close_start=180.0, close_step=2.0, volume_start=500.0),
            market_context=_market_context("NIFTY24JUL24200CE"),
        )
        _assert(result.decision == "BLOCK", "Hard floor failure should block even with a strong average")
        _assert(any(item.startswith("data_quality_score:") for item in result.hard_floor_failures), "Failed hard floor should be named")


def test_bonus_and_penalty_rules() -> None:
    ctx = _strategy_context("CE", buy_count=3, sell_count=0)
    ctx["fast_source"] = "Vol_Explosion"
    ctx["fast_signal"] = "BUY"
    ctx["option_type"] = "CE"
    bonuses, penalties = mi._predictive_bonus_and_penalty(
        strategy_context=ctx,
        profile=mi.PREDICTIVE_PROFILE_BALANCED,
        agreeing_families=["Trend", "Breakout/Volatility", "Momentum"],
        option_strength_result={"score": 68.0, "volume": {"option_volume_score": 78.0, "volume_multiple": 3.1}, "penalties": {}},
        entry_health_result={"score": 72.0, "penalties": {"proximity_to_close": 6.0}},
        option_suitability_result={"score": 66.0, "penalties": {}},
        underlying_result={"score": 64.0, "structure": {"phase": "Markup"}},
    )
    _assert(bonuses.get("confirmed_volume_explosion") == 5.0, "Confirmed Volume Explosion should add the configured bonus")
    _assert("proximity_to_close" in penalties, "Near-close risk should add an entry-health penalty")

    with patch.object(mi, "_evaluate_data_quality_v2", return_value={"score": 10.0, "components": {}, "missing": []}):
        blocked = _run_predictive(
            option_type="CE",
            strategy_context=ctx,
            index_df=_make_df(close_start=24000.0, close_step=5.0, volume_start=1000.0),
            option_df=_make_df(close_start=180.0, close_step=3.5, volume_start=800.0),
            market_context=_market_context("NIFTY24JUL24200CE"),
        )
        _assert(blocked.decision == "BLOCK", "Bonuses must not override mandatory data-quality failures")


def test_source_guards() -> None:
    mi_source = MARKET_INTELLIGENCE_PATH.read_text(encoding="utf-8", errors="replace")
    dash_source = DASHBOARD_PATH.read_text(encoding="utf-8", errors="replace")
    _assert("PREDICTIVE_V2_SHADOW" in mi_source, "Shadow mode should remain available")
    _assert("predictive_result" in dash_source and "effective_allowed" in dash_source, "Registration should route through the admission pipeline")
    _assert('"_alert_admission_mode", "PREDICTIVE_V2_SHADOW"' in dash_source, "Dashboard default mode should remain Shadow")
    _assert("static fallback such as 70" not in mi_source, "No static fallback score text should appear in the implementation")


def main() -> None:
    test_scores_are_bounded()
    test_nan_and_missing_fail_closed()
    test_stage1_rules()
    test_direction_semantics_and_rising_pe_premium()
    test_family_diversity_changes_consensus()
    test_weighted_formula_and_floor_enforcement()
    test_bonus_and_penalty_rules()
    test_source_guards()
    print("validate_predictive_admission_v2.py: PASS")


if __name__ == "__main__":
    main()
