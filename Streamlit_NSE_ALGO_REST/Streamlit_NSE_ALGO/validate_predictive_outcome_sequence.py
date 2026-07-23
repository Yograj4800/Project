from __future__ import annotations

from unittest.mock import patch

import pandas as pd

import api_helper


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _frame(rows: list[dict]) -> pd.DataFrame:
    index = pd.date_range("2026-07-17 10:00:00", periods=len(rows), freq="5min", tz="Asia/Kolkata")
    return pd.DataFrame(rows, index=index)


def main() -> None:
    target = 112.0
    stop = 96.0

    target_first = _frame([
        {"open": 100, "high": 110, "low": 98, "close": 101},
        {"open": 101, "high": 113, "low": 99, "close": 111},
        {"open": 111, "high": 111, "low": 97, "close": 108},
        {"open": 108, "high": 109, "low": 95, "close": 96},
    ])
    seq = api_helper._evaluate_target_sl_sequence(target_first, target, stop)
    _assert(seq["sequence"] == "TARGET_BEFORE_SL", "Target on candle 1 and stop on candle 3 should be target first")

    stop_first = _frame([
        {"open": 100, "high": 101, "low": 95, "close": 97},
        {"open": 97, "high": 108, "low": 97, "close": 104},
        {"open": 104, "high": 113, "low": 100, "close": 112},
    ])
    seq = api_helper._evaluate_target_sl_sequence(stop_first, target, stop)
    _assert(seq["sequence"] == "SL_BEFORE_TARGET", "Stop on candle 1 and target on candle 3 should be stop first")

    target_only = _frame([
        {"open": 100, "high": 113, "low": 98, "close": 112},
        {"open": 112, "high": 114, "low": 110, "close": 113},
    ])
    _assert(api_helper._evaluate_target_sl_sequence(target_only, target, stop)["sequence"] == "TARGET_BEFORE_SL", "Target-only path should classify as target first")

    stop_only = _frame([
        {"open": 100, "high": 101, "low": 95, "close": 96},
        {"open": 96, "high": 100, "low": 94, "close": 95},
    ])
    _assert(api_helper._evaluate_target_sl_sequence(stop_only, target, stop)["sequence"] == "SL_BEFORE_TARGET", "Stop-only path should classify as stop first")

    neither = _frame([
        {"open": 100, "high": 108, "low": 98, "close": 104},
        {"open": 104, "high": 109, "low": 99, "close": 106},
    ])
    _assert(api_helper._evaluate_target_sl_sequence(neither, target, stop)["sequence"] == "NO_EXIT_TRIGGER", "No target/stop touch should remain no-trigger")

    ambiguous = _frame([
        {"open": 100, "high": 114, "low": 95, "close": 102},
    ])
    ambiguous_seq = api_helper._evaluate_target_sl_sequence(ambiguous, target, stop)
    _assert(ambiguous_seq["sequence"] == "AMBIGUOUS_SAME_CANDLE", "Same candle touching both target and stop must remain ambiguous")
    _assert(api_helper.resolve_ambiguous_sequence_outcome(ambiguous_seq["sequence"]) is None, "Default ambiguity policy should exclude the case")

    unsorted = target_first.sort_index(ascending=False)
    seq = api_helper._evaluate_target_sl_sequence(api_helper._prepare_candidate_history_frame(unsorted), target, stop)
    _assert(seq["sequence"] == "TARGET_BEFORE_SL", "Unsorted candles should be normalized before evaluation")

    nan_frame = _frame([
        {"open": 100, "high": float("nan"), "low": 99, "close": 101},
        {"open": 101, "high": 113, "low": 99, "close": 110},
    ])
    _assert(api_helper._evaluate_target_sl_sequence(nan_frame, target, stop)["sequence"] == "OUTCOME_INVALID", "NaN candles should fail closed")
    _assert(api_helper._evaluate_target_sl_sequence(target_first, 0.0, stop)["sequence"] == "OUTCOME_INVALID", "Invalid target/stop should fail closed")

    session_df = _frame([
        {"open": 100, "high": 111, "low": 98, "close": 101},
        {"open": 101, "high": 113, "low": 99, "close": 112},
        {"open": 112, "high": 114, "low": 109, "close": 113},
        {"open": 113, "high": 115, "low": 110, "close": 114},
        {"open": 114, "high": 116, "low": 111, "close": 115},
        {"open": 115, "high": 117, "low": 112, "close": 116},
        {"open": 116, "high": 118, "low": 113, "close": 117},
    ])
    with patch.object(api_helper, "get_data_from_db", return_value=session_df):
        ce = api_helper._compute_candidate_outcomes("NIFTYCE", session_df.index[0], 100.0, 112.0, 96.0, now_ts="2026-07-17T11:00:00+05:30")
        pe = api_helper._compute_candidate_outcomes("NIFTYPE", session_df.index[0], 100.0, 112.0, 96.0, now_ts="2026-07-17T11:00:00+05:30")
    _assert(ce["target_sl_sequence_30m"] == "TARGET_BEFORE_SL", "Bought CE should use target-above / stop-below premium semantics")
    _assert(pe["target_sl_sequence_30m"] == "TARGET_BEFORE_SL", "Bought PE should use the same bought-option premium semantics")

    print("validate_predictive_outcome_sequence.py: PASS")


if __name__ == "__main__":
    main()
