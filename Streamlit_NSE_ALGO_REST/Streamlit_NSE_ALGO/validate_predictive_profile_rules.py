from __future__ import annotations

import pandas as pd

import market_intelligence as mi


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _make_df(close_start: float, close_step: float, volume_start: float) -> pd.DataFrame:
    rows = []
    for i in range(50):
        close = close_start + (close_step * i)
        rows.append({"open": close - 1, "high": close + 1, "low": close - 1, "close": close, "volume": volume_start + (i * 50)})
    return pd.DataFrame(rows, index=pd.date_range("2026-07-17 09:15:00", periods=50, freq="5min"))


def _ctx(contract: str) -> dict:
    return {
        "selected_contract": contract,
        "candidate_timestamp": "2026-07-17T10:00:00",
        "spot_age_seconds": 1.0,
        "option_ltp_age_seconds": 1.0,
        "index_candle_age_seconds": 60.0,
        "option_candle_age_seconds": 60.0,
        "engine_cycle_age_seconds": 2.0,
        "feed_healthy": True,
        "indicator_completeness_ok": True,
        "days_to_expiry": 5,
    }


def _run(profile: str, threshold: int, buy_count: int, sell_count: int) -> mi.PredictiveAdmissionResult:
    option_type = "CE"
    ctx = {
        "contract": "NIFTY24JUL24200CE",
        "alert_threshold": threshold,
        "buy_count": buy_count,
        "sell_count": sell_count,
        "stage1_candidate_direction": "CE",
        "buy_strategies": ["EMA_Trend", "Vol_Explosion", "Momentum"][:buy_count],
        "sell_strategies": ["Pattern_Rec"][:sell_count],
        "agreeing_strategies": ["EMA_Trend", "Vol_Explosion", "Momentum"][:buy_count],
        "opposing_strategies": ["Pattern_Rec"][:sell_count],
        "option_type": "CE",
        "fast_source": "Vol_Explosion",
        "fast_signal": "BUY",
    }
    return mi.evaluate_predictive_alert_admission(
        option_type=option_type,
        strategy_context=ctx,
        index_df=_make_df(24000.0, 5.0, 1000.0),
        option_df=_make_df(180.0, 3.0, 500.0),
        market_context=_ctx("NIFTY24JUL24200CE"),
        profile=profile,
        mode=mi.ALERT_ADMISSION_MODE_PREDICTIVE_V2_ACTIVE,
    )


def main() -> None:
    confirmation = _run(mi.PREDICTIVE_PROFILE_CONFIRMATION, threshold=2, buy_count=2, sell_count=0)
    _assert(not confirmation.stage1_pass, "Confirmation profile must enforce effective threshold 3")
    _assert(confirmation.user_threshold == 2, "User threshold should be preserved")
    _assert(confirmation.effective_threshold == 3, "Effective threshold should be raised to 3 for confirmation")

    balanced = _run(mi.PREDICTIVE_PROFILE_BALANCED, threshold=2, buy_count=2, sell_count=0)
    _assert(balanced.effective_threshold == 2, "Balanced profile should allow threshold 2")

    momentum = _run(mi.PREDICTIVE_PROFILE_MOMENTUM, threshold=2, buy_count=2, sell_count=0)
    _assert(momentum.effective_threshold == 2, "Momentum profile should allow threshold 2")

    print("validate_predictive_profile_rules.py: PASS")


if __name__ == "__main__":
    main()
