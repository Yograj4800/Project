from __future__ import annotations

from pathlib import Path

import pandas as pd

import market_intelligence as mi


ROOT = Path(__file__).resolve().parent
DASHBOARD_PATH = ROOT / "dashboard.py"


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _make_df(start: float, step: float, volume_start: float) -> pd.DataFrame:
    rows = []
    for i in range(30):
        close = start + (step * i)
        rows.append({"open": close - 1, "high": close + 1, "low": close - 1, "close": close, "volume": volume_start + (i * 30)})
    return pd.DataFrame(rows, index=pd.date_range("2026-07-17 09:15:00", periods=30, freq="5min"))


def main() -> None:
    source = DASHBOARD_PATH.read_text(encoding="utf-8", errors="replace")
    _assert('f"{contract[:-2]}PE"' in source, "Dashboard should derive opposite PE contract for CE")
    _assert('f"{contract[:-2]}CE"' in source, "Dashboard should derive opposite CE contract for PE")
    _assert('"opposite_option_df": _opp_df' in source, "Dashboard should pass opposite option data into market context")

    weak_ce = _make_df(180, 0.4, 500)
    weak_pe = _make_df(160, 0.1, 400)
    strong_pe = _make_df(160, 2.2, 700)
    result_good = mi._evaluate_option_premium_strength(weak_ce, option_type="CE", opposite_option_df=weak_pe, underlying_df=_make_df(24000, 5.0, 1000))
    result_bad = mi._evaluate_option_premium_strength(weak_ce, option_type="CE", opposite_option_df=strong_pe, underlying_df=_make_df(24000, 5.0, 1000))
    _assert((result_good["penalties"].get("opposite_option_strengthening") or 0.0) == 0.0, "Weak opposite option should not apply penalty")
    _assert((result_bad["penalties"].get("opposite_option_strengthening") or 0.0) > 0.0, "Strong opposite option should apply penalty")
    _assert(result_bad["opposite_option"]["status"] == "AVAILABLE", "Opposite option snapshot should be recorded")

    print("validate_opposite_option_wiring.py: PASS")


if __name__ == "__main__":
    main()
