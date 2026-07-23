from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import api_helper


ROOT = Path(__file__).resolve().parent
TMP_ROOT = ROOT / "runtime" / "validator_tmp"


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _db_path(name: str) -> Path:
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    path = TMP_ROOT / name
    if path.exists():
        path.unlink()
    return path


def _frame(start: str, closes: list[float], *, tz: str = "Asia/Kolkata") -> pd.DataFrame:
    rows = []
    for close in closes:
        rows.append({"open": close - 1, "high": close + 2, "low": close - 2, "close": close})
    index = pd.date_range(start, periods=len(rows), freq="5min", tz=tz)
    return pd.DataFrame(rows, index=index)


def main() -> None:
    base_df = _frame("2026-07-17 10:00:00", [100, 103, 106, 109, 112, 115, 118, 121])
    with patch.object(api_helper, "get_data_from_db", return_value=base_df):
        out_5m = api_helper._compute_candidate_outcomes("TEST", base_df.index[0], 100.0, 112.0, 96.0, now_ts="2026-07-17T10:06:00+05:30")
        out_10m = api_helper._compute_candidate_outcomes("TEST", base_df.index[0], 100.0, 112.0, 96.0, now_ts="2026-07-17T10:11:00+05:30")
        out_15m = api_helper._compute_candidate_outcomes("TEST", base_df.index[0], 100.0, 112.0, 96.0, now_ts="2026-07-17T10:16:00+05:30")
        out_30m = api_helper._compute_candidate_outcomes("TEST", base_df.index[0], 100.0, 112.0, 96.0, now_ts="2026-07-17T10:40:00+05:30")
        out_final = api_helper._compute_candidate_outcomes("TEST", base_df.index[0], 100.0, 112.0, 96.0, now_ts="2026-07-17T15:31:00+05:30")

    _assert(out_5m["outcome_status"] == "PARTIAL_5M", "Five-minute data should create PARTIAL_5M")
    _assert(out_10m["outcome_status"] == "PARTIAL_10M", "Ten-minute data should create PARTIAL_10M")
    _assert(out_15m["outcome_status"] == "PARTIAL_15M", "Fifteen-minute data should create PARTIAL_15M")
    _assert(out_30m["outcome_status"] == "AWAITING_SESSION_CLOSE", "Thirty-minute data must become AWAITING_SESSION_CLOSE, not FINAL")
    _assert(out_final["outcome_status"] == "FINAL", "Candidate should finalize only after same-session close")

    historical_df = _frame("2026-07-16 15:20:00", [100, 101, 102])
    with patch.object(api_helper, "get_data_from_db", return_value=historical_df):
        historical = api_helper._compute_candidate_outcomes("TEST", historical_df.index[0], 100.0, 112.0, 96.0, now_ts="2026-07-17T09:20:00+05:30")
    _assert(historical["outcome_status"] == "FINAL", "Historical prior-day candidate can finalize immediately once session data is available")

    cross_day_df = pd.concat(
        [
            _frame("2026-07-17 15:25:00", [100, 101]),
            _frame("2026-07-18 09:15:00", [140, 150]),
        ]
    )
    with patch.object(api_helper, "get_data_from_db", return_value=cross_day_df):
        close_time = api_helper._compute_candidate_outcomes("TEST", pd.Timestamp("2026-07-17 15:25:00", tz="Asia/Kolkata"), 100.0, 112.0, 96.0, now_ts="2026-07-17T15:31:00+05:30")
    _assert(close_time["outcome_status"] == "FINAL", "Close-time candidate should finalize after same-session close")
    _assert(close_time["end_of_session_price"] == 101.0, "Session outcome must not consume next-day candles")

    db_path = _db_path("predictive_session_finalization.sqlite")
    with patch.object(api_helper, "DB_FILE", str(db_path)):
        api_helper.save_alert_candidate_audit(
            {
                "candidate_id": "cand-final",
                "dedupe_key": "cand-final",
                "timestamp": "2026-07-17T10:00:00+05:30",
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
                "user_threshold": 2,
                "effective_threshold": 2,
                "agreeing_strategies": ["EMA_Trend", "Vol_Explosion"],
                "opposing_strategies": [],
                "agreeing_families": ["Trend"],
                "scores": {},
                "sub_scores": {},
                "bonuses": {},
                "penalties": {},
                "base_score": 66.0,
                "final_score": 68.0,
                "required_score": 66.0,
                "weakest_component": "strategy_consensus_score",
                "failure_reasons": [],
                "spot_price_at_candidate": 24200.0,
                "option_price_at_candidate": 100.0,
                "target_price": 112.0,
                "stop_loss_price": 96.0,
                "current_reason": "block",
                "v2_reason": "allow",
                "registered_alert_id": "",
            }
        )
        with patch.object(api_helper, "get_data_from_db", return_value=base_df):
            first_pass = api_helper.reconcile_alert_candidate_outcomes(limit=10, now_ts="2026-07-17T15:31:00+05:30")
            second_pass = api_helper.reconcile_alert_candidate_outcomes(limit=10, now_ts="2026-07-17T15:31:00+05:30")
            forced_pass = api_helper.reconcile_alert_candidate_outcomes(limit=10, force_reconcile=True, now_ts="2026-07-17T15:31:00+05:30")
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT outcome_status, outcome_calculation_version, target_sl_sequence_session FROM alert_candidate_audit WHERE candidate_id = ?",
                ("cand-final",),
            ).fetchone()
        finally:
            conn.close()

    _assert(first_pass["recomputed"] >= 1, "Initial reconciliation should process eligible rows")
    _assert(second_pass["recomputed"] == 0, "Finalized rows should not be recomputed without force/version change")
    _assert(forced_pass["recomputed"] >= 1, "Force reconcile should recompute finalized rows")
    _assert(row[0] == "FINAL", "Stored outcome status should remain FINAL after close")
    _assert(row[1] == api_helper.PREDICTIVE_OUTCOME_VERSION, "Stored outcome version should be upgraded")
    _assert(row[2] in {"TARGET_BEFORE_SL", "SL_BEFORE_TARGET", "NO_EXIT_TRIGGER", "AMBIGUOUS_SAME_CANDLE"}, "Stored target/SL sequence should be auditable")

    print("validate_predictive_session_finalization.py: PASS")


if __name__ == "__main__":
    main()
