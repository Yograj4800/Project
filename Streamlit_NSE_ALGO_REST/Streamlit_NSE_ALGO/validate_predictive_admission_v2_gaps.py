from __future__ import annotations

import pandas as pd

import market_intelligence as mi


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _make_df(close_start: float, close_step: float, volume_start: float) -> pd.DataFrame:
    rows = []
    for i in range(40):
        close = close_start + (close_step * i)
        rows.append({"open": close - 1, "high": close + 1, "low": close - 1, "close": close, "volume": volume_start + (i * 25)})
    return pd.DataFrame(rows, index=pd.date_range("2026-07-17 09:15:00", periods=40, freq="5min"))


def main() -> None:
    low = _make_df(100, 0.2, 300)
    neutral = _make_df(100, 0.2, 300)
    strong = _make_df(100, 0.2, 300)
    low.loc[low.index[-1], "volume"] = 150
    neutral.loc[neutral.index[-1], "volume"] = int(neutral["volume"].tail(20).mean())
    strong.loc[strong.index[-1], "volume"] = int(strong["volume"].tail(20).mean() * 3.0)
    spike = _make_df(100, 0.001, 100)
    spike.loc[spike.index[-1], "volume"] = 4000
    spike.loc[spike.index[-1], "close"] = spike["close"].iloc[-2]
    spike.loc[spike.index[-1], "high"] = spike["high"].iloc[-2]
    spike.loc[spike.index[-1], "low"] = spike["low"].iloc[-2]
    low_score = mi._volume_subscores(low, bullish=True)["option_volume_score"]
    neutral_score = mi._volume_subscores(neutral, bullish=True)["option_volume_score"]
    strong_score = mi._volume_subscores(strong, bullish=True)["option_volume_score"]
    spike_score = mi._volume_subscores(spike, bullish=True)["volume_price_confirmation_score"]
    _assert(low_score < neutral_score < strong_score, "Volume calibration should increase with volume multiple")
    _assert(40 <= neutral_score <= 60, "1.0x-ish volume should stay near neutral")
    _assert(spike_score <= 58, "High volume without price confirmation should be capped")

    _assert(not mi.is_nse_first_hour_risk("2026-07-17 09:14:00+05:30"), "09:14 IST should not be first-hour risk")
    _assert(mi.is_nse_first_hour_risk("2026-07-17 09:15:00+05:30"), "09:15 IST should be first-hour risk")
    _assert(mi.is_nse_first_hour_risk("2026-07-17 10:14:00+05:30"), "10:14 IST should still be first-hour risk")
    _assert(not mi.is_nse_first_hour_risk("2026-07-17 10:15:00+05:30"), "10:15 IST should end the configured first-hour window")

    print("validate_predictive_admission_v2_gaps.py: PASS")


if __name__ == "__main__":
    main()
