from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

import pandas as pd

import api_helper


def _load_candidates(db_path: Path) -> pd.DataFrame:
    conn = sqlite3.connect(str(db_path))
    try:
        return pd.read_sql_query("SELECT * FROM alert_candidate_audit", conn)
    finally:
        conn.close()


def _print_counts(title: str, series: pd.Series) -> None:
    print(f"\n{title}")
    for key, value in series.fillna("UNKNOWN").value_counts().items():
        print(f"  {key}: {int(value)}")


def _score_band(value) -> str:
    try:
        score = float(value)
    except Exception:
        return "UNKNOWN"
    floor = int(score // 10) * 10
    return f"{floor:02d}-{floor + 9:02d}"


def _response_summary(df: pd.DataFrame, label: str, return_col: str) -> None:
    if df.empty or return_col not in df.columns:
        print(f"\n{label}: no data")
        return
    numeric = pd.to_numeric(df[return_col], errors="coerce").dropna()
    print(f"\n{label}")
    print(f"  candidate_count: {int(len(df))}")
    print(f"  outcome_complete_count: {int(len(numeric))}")
    if numeric.empty:
        print("  mean_return_pct: n/a")
        return
    print(f"  mean_return_pct: {numeric.mean():.2f}")
    print(f"  median_return_pct: {numeric.median():.2f}")


def _full_session_expectancy(df: pd.DataFrame) -> None:
    final_df = df[df["outcome_status"].fillna(df.get("reconciliation_status")).astype(str).eq("FINAL")].copy()
    print("\nFull-session expectancy")
    print(f"  candidate_count: {int(len(df))}")
    print(f"  outcome_complete_count: {int(len(final_df))}")
    if final_df.empty:
        print("  expectancy: n/a")
        return
    final_df["score_band"] = final_df["final_score"].apply(_score_band)
    final_df["session_return"] = pd.to_numeric(final_df["end_of_session_return_pct"], errors="coerce")
    grouped = final_df.dropna(subset=["session_return"]).groupby("score_band")
    if grouped.ngroups == 0:
        print("  expectancy: n/a")
        return
    for band, group in grouped:
        print(f"  {band}: candidates={len(group)} complete={group['session_return'].notna().sum()} mean_return_pct={group['session_return'].mean():.2f}")


def _ambiguity_report(df: pd.DataFrame) -> None:
    sequence_col = "target_sl_sequence_session" if "target_sl_sequence_session" in df.columns else "end_of_session_outcome"
    if sequence_col not in df.columns:
        print("\nAmbiguous same-candle cases: no data")
        return
    ambiguous = df[df[sequence_col].fillna("").eq("AMBIGUOUS_SAME_CANDLE")]
    conservative = ambiguous[sequence_col].map(
        lambda value: api_helper.resolve_ambiguous_sequence_outcome(value, api_helper.PREDICTIVE_AMBIGUITY_POLICY_CONSERVATIVE)
    ).value_counts()
    optimistic = ambiguous[sequence_col].map(
        lambda value: api_helper.resolve_ambiguous_sequence_outcome(value, api_helper.PREDICTIVE_AMBIGUITY_POLICY_OPTIMISTIC)
    ).value_counts()
    print("\nAmbiguous same-candle cases")
    print(f"  ambiguous_count: {int(len(ambiguous))}")
    print(f"  excluded_count: {int(len(ambiguous))}")
    print(f"  conservative_result: {dict(conservative)}")
    print(f"  optimistic_result: {dict(optimistic)}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Summarize predictive alert admission candidate audit data.")
    parser.add_argument("--db", default=str(api_helper.DB_FILE), help="Path to the SQLite database")
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        raise SystemExit(f"Database not found: {db_path}")

    df = _load_candidates(db_path)
    if df.empty:
        print("No predictive admission audit rows found.")
        return

    print(f"Rows: {len(df)}")
    for column in ("current_decision", "v2_decision", "comparison", "profile", "mode", "side", "outcome_status"):
        if column in df.columns:
            _print_counts(column, df[column])

    _response_summary(df, "5-minute response", "return_5m_pct" if "return_5m_pct" in df.columns else "return_after_5m")
    _response_summary(df, "15-minute response", "return_15m_pct" if "return_15m_pct" in df.columns else "return_after_15m")
    _response_summary(df, "30-minute response", "return_30m_pct" if "return_30m_pct" in df.columns else "return_after_30m")
    _response_summary(df[df["outcome_status"].fillna("").eq("FINAL")], "Full-session response", "end_of_session_return_pct")
    _ambiguity_report(df)
    _full_session_expectancy(df)


if __name__ == "__main__":
    main()
