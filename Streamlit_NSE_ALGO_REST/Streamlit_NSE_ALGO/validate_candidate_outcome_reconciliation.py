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


def _option_df() -> pd.DataFrame:
    rows = []
    for i in range(12):
        close = 100 + (i * 5)
        rows.append({"open": close - 1, "high": close + 3, "low": close - 2, "close": close, "volume": 1000 + (i * 50)})
    return pd.DataFrame(rows, index=pd.date_range("2026-07-17 10:00:00", periods=12, freq="5min"))


def main() -> None:
    db_path = _db_path("candidate_reconcile.sqlite")
    with patch.object(api_helper, "DB_FILE", str(db_path)):
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                """
                CREATE TABLE trade_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    contract TEXT NOT NULL,
                    entry_time TEXT,
                    exit_time TEXT,
                    exit_reason TEXT,
                    profit_inr REAL
                )
                """
            )
            conn.execute(
                "INSERT INTO trade_history (contract, entry_time, exit_time, exit_reason, profit_inr) VALUES (?,?,?,?,?)",
                ("NIFTY24JUL24200CE", "2026-07-17T10:05:00", "2026-07-17T10:25:00", "TARGET", 1500.0),
            )
            conn.commit()
        finally:
            conn.close()

        api_helper._ensure_trade_history_table()
        conn = sqlite3.connect(str(db_path))
        try:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(trade_history)")}
        finally:
            conn.close()
        for required in ("uuid", "contract", "side", "entry_time", "exit_time", "exit_reason", "profit_inr"):
            _assert(required in cols, f"Migration should add missing trade_history column: {required}")

        api_helper.save_alert_candidate_audit(
            {
                "candidate_id": "cand-1",
                "dedupe_key": "cand-1",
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
                "user_threshold": 2,
                "effective_threshold": 2,
                "agreeing_strategies": ["EMA_Trend", "Vol_Explosion"],
                "opposing_strategies": [],
                "agreeing_families": ["Trend", "Breakout/Volatility"],
                "scores": {},
                "sub_scores": {},
                "bonuses": {},
                "penalties": {},
                "base_score": 66.0,
                "final_score": 68.0,
                "required_score": 66.0,
                "weakest_component": "strategy_consensus_score",
                "failure_reasons": {},
                "spot_price_at_candidate": 24200.0,
                "option_price_at_candidate": 100.0,
                "target_price": 112.0,
                "stop_loss_price": 96.0,
                "current_reason": "block",
                "v2_reason": "allow",
                "registered_alert_id": "",
            }
        )
        api_helper.save_alert_candidate_audit(
            {
                "candidate_id": "cand-2",
                "dedupe_key": "cand-2",
                "timestamp": "2026-07-17T10:35:00",
                "market_date": "2026-07-17",
                "symbol": "NIFTY 50",
                "side": "CE",
                "contract": "NIFTY24JUL24200CE",
                "profile": "BALANCED",
                "mode": "PREDICTIVE_V2_SHADOW",
                "current_decision": "BLOCK",
                "v2_decision": "BLOCK",
                "comparison": "BOTH_BLOCK",
                "buy_count": 2,
                "sell_count": 0,
                "threshold_value": 2,
                "user_threshold": 2,
                "effective_threshold": 2,
                "agreeing_strategies": ["EMA_Trend", "Vol_Explosion"],
                "opposing_strategies": [],
                "agreeing_families": ["Trend", "Breakout/Volatility"],
                "scores": {},
                "sub_scores": {},
                "bonuses": {},
                "penalties": {},
                "base_score": 60.0,
                "final_score": 60.0,
                "required_score": 66.0,
                "weakest_component": "strategy_consensus_score",
                "failure_reasons": {},
                "spot_price_at_candidate": 24200.0,
                "option_price_at_candidate": 135.0,
                "target_price": 145.0,
                "stop_loss_price": 130.0,
                "current_reason": "block",
                "v2_reason": "block",
                "registered_alert_id": "",
            }
        )

        with patch.object(api_helper, "get_data_from_db", return_value=_option_df()):
            api_helper.reconcile_alert_candidate_outcomes(limit=10)

        conn = sqlite3.connect(str(db_path))
        try:
            rows = conn.execute(
                """
                SELECT candidate_id, registered_alert_id, trade_link_status, option_price_after_1_candle,
                       option_price_after_2_candles, option_price_after_3_candles, max_favourable_excursion,
                       max_adverse_excursion, simulated_target_hit, simulated_sl_hit, reconciliation_status
                FROM alert_candidate_audit
                ORDER BY candidate_id
                """
            ).fetchall()
        finally:
            conn.close()

    first = rows[0]
    second = rows[1]
    _assert(first[2] in {"BOUNDED_WINDOW", "REGISTERED_ALERT_ID", "EXACT_UUID"}, "First candidate should link to the later trade inside the window")
    _assert(first[3] is not None and first[4] is not None and first[5] is not None, "Forward 1/2/3 candle prices should populate")
    _assert(first[6] is not None and first[7] is not None, "MFE and MAE should populate")
    _assert(second[2] == "UNMATCHED", "Candidate after the trade should remain unmatched")

    print("validate_candidate_outcome_reconciliation.py: PASS")


if __name__ == "__main__":
    main()
