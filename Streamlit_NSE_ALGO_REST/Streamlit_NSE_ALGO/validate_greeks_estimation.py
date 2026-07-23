from __future__ import annotations

import math

import pandas as pd

import market_intelligence as mi


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _make_df() -> pd.DataFrame:
    rows = []
    for i in range(40):
        close = 180 + (i * 1.2)
        rows.append({"open": close - 1, "high": close + 2, "low": close - 2, "close": close, "volume": 1000 + (i * 20)})
    return pd.DataFrame(rows, index=pd.date_range("2026-07-17 09:15:00", periods=40, freq="5min"))


def main() -> None:
    ce = mi.calculate_bs_greeks(24200, 24200, 7 / 365.0, 0.065, 0.18, "CE")
    pe = mi.calculate_bs_greeks(24200, 24200, 7 / 365.0, 0.065, 0.18, "PE")
    _assert(0 < ce["delta"] < 1, "CE delta should be positive")
    _assert(-1 < pe["delta"] < 0, "PE delta should be negative")
    _assert(abs(ce["gamma"] - pe["gamma"]) < 1e-6, "Gamma should be symmetric for CE/PE")
    _assert(ce["theta"] < 0 and pe["theta"] < 0, "Theta should be negative for long options")
    _assert(ce["vega"] > 0 and pe["vega"] > 0, "Vega should be positive")

    analysis = mi.get_greeks_analysis(_make_df(), spot=24200, strike=24200, days_to_expiry=5, option_type="CE")
    _assert(analysis["greeks_source"] == "ESTIMATED_BLACK_SCHOLES", "Greeks source should be labelled estimated")
    _assert(analysis["iv_source"] == "IMPLIED_FROM_PREMIUM", "IV source should be labelled derived from premium")

    invalid = mi.get_greeks_analysis(_make_df().iloc[:5], spot=24200, strike=24200, days_to_expiry=0, option_type="CE")
    _assert(not invalid["valid"], "Zero expiry or invalid IV should fail closed")
    _assert(invalid["greeks_status"] == "UNAVAILABLE", "Invalid Greeks should be marked unavailable")

    impossible = mi.calculate_bs_greeks(24200, 24200, 7 / 365.0, 0.065, 0.0, "CE")
    _assert(not impossible["valid"], "Zero IV should not produce valid Greeks")

    print("validate_greeks_estimation.py: PASS")


if __name__ == "__main__":
    main()
