from __future__ import annotations

import argparse
import sqlite3

import api_helper


def _count_remaining(conn: sqlite3.Connection, version: str) -> int:
    row = conn.execute(
        """
        SELECT COUNT(*)
        FROM alert_candidate_audit
        WHERE outcome_calculation_version IS NULL
           OR outcome_calculation_version != ?
           OR outcome_status IS NULL
           OR outcome_status IN ('PENDING', 'PARTIAL_5M', 'PARTIAL_10M', 'PARTIAL_15M', 'PARTIAL_30M', 'AWAITING_SESSION_CLOSE', 'FAILED')
        """,
        (version,),
    ).fetchone()
    return int(row[0] or 0)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch-size", type=int, default=200)
    parser.add_argument("--recompute-version", default=api_helper.PREDICTIVE_OUTCOME_VERSION)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force-reconcile", action="store_true")
    args = parser.parse_args()

    api_helper._ensure_alert_candidate_audit_table()
    conn = sqlite3.connect(api_helper.DB_FILE, timeout=30, check_same_thread=False)
    try:
        remaining = _count_remaining(conn, args.recompute_version)
    finally:
        conn.close()

    summary = {
        "examined": 0,
        "recomputed": 0,
        "finalized": 0,
        "partial": 0,
        "ambiguous_same_candle": 0,
        "failed": 0,
    }
    while remaining > 0:
        batch = api_helper.reconcile_alert_candidate_outcomes(
            limit=args.batch_size,
            force_reconcile=args.force_reconcile,
            recompute_version=args.recompute_version,
            dry_run=args.dry_run,
        )
        for key in summary:
            summary[key] += int(batch.get(key, 0) or 0)
        if args.dry_run or int(batch.get("examined", 0) or 0) == 0:
            break
        conn = sqlite3.connect(api_helper.DB_FILE, timeout=30, check_same_thread=False)
        try:
            remaining = _count_remaining(conn, args.recompute_version)
        finally:
            conn.close()

    for key in ("examined", "recomputed", "finalized", "partial", "ambiguous_same_candle", "failed"):
        print(f"{key}: {summary[key]}")


if __name__ == "__main__":
    main()
