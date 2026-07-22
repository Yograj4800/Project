"""
market_intelligence.py
Module 1 — Market Structure Engine

Detects swing pivots (swing highs / swing lows) in OHLC data,
classifies each as HH / HL / LH / LL, determines the current
trend phase (Markup / Markdown / Accumulation / Distribution / Choppy),
and produces a structure_score (0–100) ready for the Trade Confidence Engine.

Usage:
    from market_intelligence import analyze_market_structure

    result = analyze_market_structure(df)
    print(result["phase"])          # "Markup"
    print(result["structure"])      # [{"label":"HH","price":24200,...}, ...]
    print(result["score"])          # 78
    print(result["summary"])        # "Markup — HH+HL confirmed. Strong bullish structure."
"""

from __future__ import annotations

import pandas as pd
import numpy as np
from datetime import datetime
from typing import Optional


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 1 — Swing Pivot Detection
# ─────────────────────────────────────────────────────────────────────────────

def detect_swing_pivots(
    df: pd.DataFrame,
    left_bars: int = 5,
    right_bars: int = 5,
) -> pd.DataFrame:
    """
    Scan every candle and mark it as a swing high or swing low.

    A swing high at index i:   high[i] > high[j] for ALL j in [i-left_bars, i+right_bars]
    A swing low at index i:    low[i]  < low[j]  for ALL j in [i-left_bars, i+right_bars]

    Requires at least (left_bars + right_bars + 1) rows.

    Returns a DataFrame with columns:
        timestamp, price, pivot_type ("SH" | "SL"), index_pos
    Sorted oldest → newest.
    """
    if df is None or len(df) < left_bars + right_bars + 1:
        return pd.DataFrame(columns=["timestamp", "price", "pivot_type", "index_pos"])

    data   = df.copy().reset_index()
    highs  = data["high"].values
    lows   = data["low"].values
    n      = len(data)

    # Resolve the timestamp column
    ts_col = "timestamp" if "timestamp" in data.columns else data.columns[0]

    pivots = []
    for i in range(left_bars, n - right_bars):
        window_h = list(highs[i - left_bars: i]) + list(highs[i + 1: i + right_bars + 1])
        window_l = list(lows[i  - left_bars: i]) + list(lows[i  + 1: i + right_bars + 1])

        if highs[i] > max(window_h):
            pivots.append({
                "timestamp":  data[ts_col].iloc[i],
                "price":      float(highs[i]),
                "pivot_type": "SH",
                "index_pos":  i,
            })
        elif lows[i] < min(window_l):
            pivots.append({
                "timestamp":  data[ts_col].iloc[i],
                "price":      float(lows[i]),
                "pivot_type": "SL",
                "index_pos":  i,
            })

    return pd.DataFrame(pivots)


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 2 — HH / HL / LH / LL Classification
# ─────────────────────────────────────────────────────────────────────────────

def classify_pivots(pivot_df: pd.DataFrame) -> list[dict]:
    """
    Walk through the pivot list and attach a label to each pivot:
        HH  — Higher High  (new swing high above the previous swing high)
        HL  — Higher Low   (new swing low above the previous swing low)
        LH  — Lower High   (new swing high below the previous swing high)
        LL  — Lower Low    (new swing low below the previous swing low)
        SH1 / SL1          — first pivot of each type (no comparison yet)

    Returns a list of dicts (one per pivot), newest last.
    """
    if pivot_df is None or pivot_df.empty:
        return []

    rows             = pivot_df.to_dict("records")
    last_sh: Optional[dict] = None
    last_sl: Optional[dict] = None
    classified       = []

    for row in rows:
        entry = {
            "timestamp":  row["timestamp"],
            "price":      row["price"],
            "pivot_type": row["pivot_type"],
            "index_pos":  row["index_pos"],
            "label":      None,
        }

        if row["pivot_type"] == "SH":
            if last_sh is None:
                entry["label"] = "SH1"
            elif row["price"] > last_sh["price"]:
                entry["label"] = "HH"
            else:
                entry["label"] = "LH"
            last_sh = entry

        else:  # SL
            if last_sl is None:
                entry["label"] = "SL1"
            elif row["price"] > last_sl["price"]:
                entry["label"] = "HL"
            else:
                entry["label"] = "LL"
            last_sl = entry

        classified.append(entry)

    return classified


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 3 — Trend Phase Classifier
# ─────────────────────────────────────────────────────────────────────────────

_PHASE_RULES = {
    # (last_sh_label, last_sl_label) → phase
    ("HH", "HL"): "Markup",
    ("HH", "SL1"): "Markup",       # early stage, only one SL so far
    ("LH", "LL"): "Markdown",
    ("LH", "SL1"): "Markdown",
    ("LH", "HL"): "Distribution",  # highs weakening, lows still holding
    ("HH", "LL"): "Accumulation",  # lows weakening, highs still pushing up
    ("SH1", "HL"): "Accumulation", # early recovery
    ("SH1", "SL1"): "Choppy",
}

def get_trend_phase(classified: list[dict]) -> dict:
    """
    Derive the trend phase from the last swing-high label and last swing-low label.

    Returns:
        phase       : "Markup" | "Markdown" | "Accumulation" | "Distribution" | "Choppy"
        last_sh     : most recent swing-high entry (dict or None)
        last_sl     : most recent swing-low entry  (dict or None)
        description : one-line human-readable description
    """
    if not classified:
        return {"phase": "Choppy", "last_sh": None, "last_sl": None,
                "description": "No pivots detected — insufficient data."}

    # Pull the most recent SH and SL
    last_sh = next((p for p in reversed(classified) if p["pivot_type"] == "SH"), None)
    last_sl = next((p for p in reversed(classified) if p["pivot_type"] == "SL"), None)

    sh_label = last_sh["label"] if last_sh else "None"
    sl_label = last_sl["label"] if last_sl else "None"
    phase    = _PHASE_RULES.get((sh_label, sl_label), "Choppy")

    _desc = {
        "Markup":       f"Markup confirmed — {sh_label} + {sl_label}. Bullish structure intact.",
        "Markdown":     f"Markdown confirmed — {sh_label} + {sl_label}. Bearish structure intact.",
        "Distribution": f"Distribution — highs weakening ({sh_label}) but lows holding ({sl_label}). Watch for breakdown.",
        "Accumulation": f"Accumulation — lows weakening ({sl_label}) but highs pushing ({sh_label}). Watch for breakout.",
        "Choppy":       f"Choppy / unclear — {sh_label} + {sl_label}. No actionable structure.",
    }

    return {
        "phase":       phase,
        "last_sh":     last_sh,
        "last_sl":     last_sl,
        "sh_label":    sh_label,
        "sl_label":    sl_label,
        "description": _desc.get(phase, "Unknown"),
    }


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 4 — Structure Score (0–100)
# ─────────────────────────────────────────────────────────────────────────────

_PHASE_BASE_SCORE = {
    "Markup":       75,
    "Markdown":     25,
    "Distribution": 40,
    "Accumulation": 60,
    "Choppy":       50,
}

def _score_structure(classified: list[dict], phase_result: dict) -> int:
    """
    Score the market structure on a 0–100 scale where
    100 = strongest possible bullish structure,
    0   = strongest possible bearish structure,
    50  = completely neutral / choppy.

    Adjustments on top of the phase base score:
      +10  if the last 3 pivots all confirm the trend (e.g. HH + HL + HH)
      +5   if there are ≥4 consecutive confirming pivots
      −10  if the most recent pivot contradicts the phase
      ±0   otherwise
    """
    if not classified or not phase_result:
        return 50

    phase = phase_result.get("phase", "Choppy")
    score = _PHASE_BASE_SCORE.get(phase, 50)

    # Look at last 4 pivots
    recent = classified[-4:]
    bullish_labels = {"HH", "HL"}
    bearish_labels = {"LH", "LL"}

    bullish_count = sum(1 for p in recent if p.get("label") in bullish_labels)
    bearish_count = sum(1 for p in recent if p.get("label") in bearish_labels)

    if phase in ("Markup", "Accumulation"):
        if bullish_count >= 3:
            score += 10
        if bullish_count == 4:
            score += 5
        if bearish_count >= 2:
            score -= 10
    elif phase in ("Markdown", "Distribution"):
        if bearish_count >= 3:
            score -= 10
        if bearish_count == 4:
            score -= 5
        if bullish_count >= 2:
            score += 10

    return max(0, min(100, score))


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 5 — Breakout Pre-Alert
# ─────────────────────────────────────────────────────────────────────────────

def _breakout_alert(df: pd.DataFrame, classified: list[dict]) -> dict:
    """
    Checks if the current candle is approaching a key swing level
    (within 0.3% of the last swing high or swing low), flagging a
    potential breakout or breakdown before it happens.
    """
    if df is None or df.empty or not classified:
        return {"alert": False, "type": None, "level": None, "distance_pct": None}

    current_price = float(df["close"].iloc[-1])

    last_sh = next((p for p in reversed(classified) if p["pivot_type"] == "SH"), None)
    last_sl = next((p for p in reversed(classified) if p["pivot_type"] == "SL"), None)

    threshold_pct = 0.003  # 0.30%

    if last_sh:
        dist_up = (last_sh["price"] - current_price) / last_sh["price"]
        if 0 <= dist_up <= threshold_pct:
            return {
                "alert":        True,
                "type":         "breakout",
                "level":        last_sh["price"],
                "label":        last_sh.get("label", "SH"),
                "distance_pct": round(dist_up * 100, 3),
                "message":      f"Approaching {last_sh.get('label','SH')} at ₹{last_sh['price']:,.2f} "
                                f"({dist_up*100:.2f}% above) — breakout watch.",
            }

    if last_sl:
        dist_dn = (current_price - last_sl["price"]) / current_price
        if 0 <= dist_dn <= threshold_pct:
            return {
                "alert":        True,
                "type":         "breakdown",
                "level":        last_sl["price"],
                "label":        last_sl.get("label", "SL"),
                "distance_pct": round(dist_dn * 100, 3),
                "message":      f"Approaching {last_sl.get('label','SL')} at ₹{last_sl['price']:,.2f} "
                                f"({dist_dn*100:.2f}% below) — breakdown watch.",
            }

    return {"alert": False, "type": None, "level": None, "distance_pct": None}


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 6 — Master Entry Point
# ─────────────────────────────────────────────────────────────────────────────

def analyze_market_structure(
    df: pd.DataFrame,
    left_bars: int = 5,
    right_bars: int = 5,
) -> dict:
    """
    Full Module 1 pipeline. Runs on any OHLCV DataFrame.

    Parameters
    ----------
    df        : OHLCV DataFrame with columns [open, high, low, close, volume].
                Index can be timestamps or integers.
    left_bars : number of bars to the left of a pivot for confirmation.
    right_bars: number of bars to the right of a pivot for confirmation.

    Returns
    -------
    {
      "phase"       : str,           # "Markup" | "Markdown" | "Distribution" | "Accumulation" | "Choppy"
      "score"       : int,           # 0–100 structure strength
      "score_label" : str,           # "Strong Bullish" | "Bullish" | "Neutral" | "Bearish" | "Strong Bearish"
      "structure"   : list[dict],    # all classified pivots, newest last
      "last_sh"     : dict | None,   # most recent swing high
      "last_sl"     : dict | None,   # most recent swing low
      "sh_label"    : str,           # HH / LH / SH1 / None
      "sl_label"    : str,           # HL / LL / SL1 / None
      "breakout"    : dict,          # pre-alert dict
      "summary"     : str,           # one-line narrative
      "pivot_count" : int,
    }
    """
    empty = {
        "phase": "Choppy", "score": 50, "score_label": "Neutral",
        "structure": [], "last_sh": None, "last_sl": None,
        "sh_label": "None", "sl_label": "None",
        "breakout": {"alert": False}, "summary": "Insufficient data.",
        "pivot_count": 0,
    }

    if df is None or len(df) < left_bars + right_bars + 5:
        return empty

    required = {"high", "low", "close"}
    if not required.issubset(df.columns):
        return empty

    # Step 1 — find swing pivots
    pivot_df   = detect_swing_pivots(df, left_bars, right_bars)
    if pivot_df.empty:
        return {**empty, "summary": "No swing pivots found — try shorter left/right bars or more data."}

    # Step 2 — classify HH / HL / LH / LL
    classified = classify_pivots(pivot_df)

    # Step 3 — trend phase
    phase_result = get_trend_phase(classified)

    # Step 4 — structure score
    score = _score_structure(classified, phase_result)

    # Step 5 — score label
    if score >= 80:
        score_label = "Strong Bullish"
    elif score >= 65:
        score_label = "Bullish"
    elif score >= 50:
        score_label = "Neutral-Bullish"
    elif score >= 35:
        score_label = "Neutral-Bearish"
    elif score >= 20:
        score_label = "Bearish"
    else:
        score_label = "Strong Bearish"

    # Step 6 — breakout pre-alert
    breakout = _breakout_alert(df, classified)

    # Step 7 — narrative summary
    phase     = phase_result["phase"]
    sh_label  = phase_result.get("sh_label", "None")
    sl_label  = phase_result.get("sl_label", "None")
    last_sh   = phase_result.get("last_sh")
    last_sl   = phase_result.get("last_sl")

    sh_str = f"SH ₹{last_sh['price']:,.2f}" if last_sh else "no SH"
    sl_str = f"SL ₹{last_sl['price']:,.2f}" if last_sl else "no SL"

    if breakout.get("alert"):
        summary = f"{phase} ({score_label}, {score}/100) | {breakout['message']}"
    else:
        summary = (
            f"{phase} structure ({score_label}, {score}/100) — "
            f"{sh_label} at {sh_str}, {sl_label} at {sl_str}. "
            f"{phase_result.get('description', '')}"
        )

    return {
        "phase":       phase,
        "score":       score,
        "score_label": score_label,
        "structure":   classified,
        "last_sh":     last_sh,
        "last_sl":     last_sl,
        "sh_label":    sh_label,
        "sl_label":    sl_label,
        "breakout":    breakout,
        "summary":     summary,
        "pivot_count": len(classified),
    }


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 7 — Integration helpers for strategies.py
# ─────────────────────────────────────────────────────────────────────────────

def structure_signal(df: pd.DataFrame) -> dict:
    """
    Thin wrapper that maps the market structure result into the
    standard signal dict format used by master_algo_brain_v2.

    Returns {"action": "BUY"|"SELL"|"WAIT", "signal": str, "score": int}
    """
    result = analyze_market_structure(df)
    phase  = result["phase"]
    score  = result["score"]

    if phase == "Markup" and score >= 65:
        action = "BUY"
        signal = f"Market Structure: {result['sh_label']}+{result['sl_label']} — Markup confirmed"
    elif phase == "Markdown" and score <= 35:
        action = "SELL"
        signal = f"Market Structure: {result['sh_label']}+{result['sl_label']} — Markdown confirmed"
    elif phase == "Accumulation" and score >= 55:
        action = "BUY"
        signal = f"Market Structure: Accumulation — early long build-up"
    elif phase == "Distribution" and score <= 45:
        action = "SELL"
        signal = f"Market Structure: Distribution — smart money exiting"
    else:
        action = "WAIT"
        signal = f"Market Structure: {phase} — no clear bias"

    return {
        "action":      action,
        "signal":      signal,
        "score":       score,
        "score_label": result["score_label"],
        "phase":       phase,
        "sh_label":    result["sh_label"],
        "sl_label":    result["sl_label"],
        "summary":     result["summary"],
        "breakout":    result["breakout"],
        "tsl_trigger": result["last_sh"]["price"] if action == "BUY"  and result["last_sh"] else 0,
        "tsl_trail":   result["last_sl"]["price"] if action == "SELL" and result["last_sl"] else 0,
    }


# ══════════════════════════════════════════════════════════════════════════════
# MODULE 2 — OI ANALYTICS
# ══════════════════════════════════════════════════════════════════════════════

def analyze_oi_activity(df: pd.DataFrame, lookback: int = 14) -> dict:
    """
    Classifies the current candle's market activity using price+volume patterns
    as a proxy for Open Interest (real OI available via getOptionChain).

    Long Build-up   : Price↑ + Volume↑  → fresh long positions entering  (Bullish)
    Short Covering  : Price↑ + Volume↓  → shorts exiting under pressure   (Weakly Bullish)
    Short Build-up  : Price↓ + Volume↑  → fresh short positions entering  (Bearish)
    Long Unwinding  : Price↓ + Volume↓  → longs exiting                   (Weakly Bearish)
    """
    empty = {"activity": "Unknown", "oi_score": 50, "bias": "Neutral",
             "signal": "WAIT", "price_change": 0.0, "vol_ratio": 1.0,
             "summary": "Insufficient data for OI analysis."}

    if df is None or len(df) < max(lookback, 3):
        return empty

    try:
        prev_close  = float(df["close"].iloc[-2])
        curr_close  = float(df["close"].iloc[-1])
        price_chg   = curr_close - prev_close
        price_pct   = price_chg / prev_close * 100 if prev_close > 0 else 0

        avg_vol  = float(df["volume"].rolling(lookback).mean().iloc[-1])
        curr_vol = float(df["volume"].iloc[-1])
        vol_ratio = curr_vol / avg_vol if avg_vol > 0 else 1.0

        price_up  = price_chg > 0
        vol_high  = vol_ratio > 1.15
        vol_low   = vol_ratio < 0.85

        if price_up and vol_high:
            activity, oi_score, bias, signal = "Long Build-up",  80, "Bullish",        "BUY"
        elif price_up and vol_low:
            activity, oi_score, bias, signal = "Short Covering", 62, "Weakly Bullish", "BUY"
        elif price_up:
            activity, oi_score, bias, signal = "Long Build-up (mod)", 65, "Bullish",   "BUY"
        elif not price_up and vol_high:
            activity, oi_score, bias, signal = "Short Build-up", 20, "Bearish",        "SELL"
        elif not price_up and vol_low:
            activity, oi_score, bias, signal = "Long Unwinding", 38, "Weakly Bearish", "SELL"
        else:
            activity, oi_score, bias, signal = "Long Unwinding (mod)", 42, "Weakly Bearish", "SELL"

        return {
            "activity":     activity,
            "oi_score":     oi_score,
            "bias":         bias,
            "signal":       signal,
            "price_change": round(price_chg, 2),
            "price_pct":    round(price_pct, 3),
            "vol_ratio":    round(vol_ratio, 2),
            "avg_vol":      round(avg_vol, 0),
            "curr_vol":     round(curr_vol, 0),
            "summary": (f"{activity} — Price {'↑' if price_up else '↓'} {abs(price_pct):.2f}%, "
                        f"Vol {vol_ratio:.1f}x avg. {bias} bias."),
        }
    except Exception as e:
        return {**empty, "summary": f"OI analysis error: {e}"}


# ══════════════════════════════════════════════════════════════════════════════
# MODULE 3 — GREEKS ENGINE
# ══════════════════════════════════════════════════════════════════════════════

import math as _math

def _norm_cdf(x: float) -> float:
    """Cumulative standard normal distribution using math.erfc (accurate to 1e-7)."""
    return 0.5 * _math.erfc(-x / _math.sqrt(2))

def _norm_pdf(x: float) -> float:
    """Standard normal probability density function."""
    return _math.exp(-0.5 * x * x) / _math.sqrt(2 * _math.pi)

def calculate_bs_greeks(S: float, K: float, T: float, r: float,
                        sigma: float, option_type: str = "CE") -> dict:
    """
    Black-Scholes option Greeks.

    Parameters
    ----------
    S     : Current spot price
    K     : Strike price
    T     : Time to expiry in YEARS  (days/365)
    r     : Risk-free rate (e.g. 0.065 for 6.5%)
    sigma : Implied / historical volatility (annualised, e.g. 0.18 for 18%)
    option_type : "CE" | "PE"

    Returns
    -------
    dict with delta, gamma, theta (per day), vega (per 1% IV change), rho
    """
    zero = {"delta": 0.0, "gamma": 0.0, "theta": 0.0,
            "vega": 0.0, "rho": 0.0, "iv": sigma, "valid": False}
    if T <= 1e-6 or sigma <= 1e-6 or S <= 0 or K <= 0:
        return zero

    try:
        sqrt_T = _math.sqrt(T)
        d1 = (_math.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * sqrt_T)
        d2 = d1 - sigma * sqrt_T

        gamma = _norm_pdf(d1) / (S * sigma * sqrt_T)
        vega  = S * _norm_pdf(d1) * sqrt_T / 100      # per 1% change in IV

        if option_type.upper() in ("CE", "CALL", "C"):
            delta = _norm_cdf(d1)
            theta = (-(S * _norm_pdf(d1) * sigma) / (2 * sqrt_T)
                     - r * K * _math.exp(-r * T) * _norm_cdf(d2)) / 365
            rho   = K * T * _math.exp(-r * T) * _norm_cdf(d2) / 100
        else:
            delta = _norm_cdf(d1) - 1
            theta = (-(S * _norm_pdf(d1) * sigma) / (2 * sqrt_T)
                     + r * K * _math.exp(-r * T) * _norm_cdf(-d2)) / 365
            rho   = -K * T * _math.exp(-r * T) * _norm_cdf(-d2) / 100

        return {
            "delta": round(delta,  4),
            "gamma": round(gamma,  6),
            "theta": round(theta,  4),
            "vega":  round(vega,   4),
            "rho":   round(rho,    4),
            "iv":    round(sigma,  4),
            "d1":    round(d1,     4),
            "d2":    round(d2,     4),
            "valid": True,
        }
    except Exception:
        return zero


def estimate_historical_volatility(df: pd.DataFrame, window: int = 20) -> float:
    """Annualised historical volatility from log-returns (proxy for IV)."""
    if df is None or len(df) < window + 1:
        return 0.18   # default 18% if insufficient data
    try:
        log_ret = np.log(df["close"] / df["close"].shift(1)).dropna()
        hv = float(log_ret.rolling(window).std().iloc[-1]) * _math.sqrt(252)
        return max(0.05, min(hv, 1.5))   # clamp between 5% and 150%
    except Exception:
        return 0.18


def get_greeks_analysis(df: pd.DataFrame, spot: float, strike: float,
                        days_to_expiry: int = 7,
                        option_type: str = "CE",
                        r: float = 0.065) -> dict:
    """
    Full Greeks analysis combining BS model with estimated IV.
    Returns Greeks + moneyness classification + key signals.
    """
    iv    = estimate_historical_volatility(df)
    T     = max(days_to_expiry, 1) / 365.0
    gk    = calculate_bs_greeks(spot, strike, T, r, iv, option_type)

    # Moneyness
    if option_type.upper() in ("CE", "CALL"):
        intrinsic = max(0.0, spot - strike)
        if spot > strike * 1.005:   moneyness = "ITM"
        elif spot < strike * 0.995: moneyness = "OTM"
        else:                        moneyness = "ATM"
    else:
        intrinsic = max(0.0, strike - spot)
        if spot < strike * 0.995:   moneyness = "ITM"
        elif spot > strike * 1.005: moneyness = "OTM"
        else:                        moneyness = "ATM"

    # Gamma signal: high gamma near ATM + close to expiry = explosive potential
    gamma_signal = "🔥 High Gamma" if (gk["gamma"] > 0.0003 and days_to_expiry <= 5) else \
                   "⚡ Active"      if  gk["gamma"] > 0.0001 else "Moderate"

    return {
        **gk,
        "spot":          spot,
        "strike":        strike,
        "days_to_expiry": days_to_expiry,
        "option_type":   option_type,
        "iv_pct":        round(iv * 100, 2),
        "intrinsic":     round(intrinsic, 2),
        "moneyness":     moneyness,
        "gamma_signal":  gamma_signal,
        "summary": (f"{option_type} {moneyness} | Delta {gk['delta']:.2f} | "
                    f"Gamma {gk['gamma']:.4f} ({gamma_signal}) | "
                    f"Theta ₹{gk['theta']:.2f}/day | IV {iv*100:.1f}%"),
    }


# ══════════════════════════════════════════════════════════════════════════════
# MODULE 4 — INSTITUTIONAL ENGINE  (VWAP + Volume Profile)
# ══════════════════════════════════════════════════════════════════════════════

def calculate_vwap(df: pd.DataFrame) -> dict:
    """
    Intraday VWAP with ±1σ and ±2σ bands.
    Resets at each calendar day's open using the index date.
    """
    if df is None or len(df) < 3:
        return {"vwap": None, "upper1": None, "upper2": None,
                "lower1": None, "lower2": None}

    data = df.copy()
    data["tp"] = (data["high"] + data["low"] + data["close"]) / 3

    # Group by calendar date so VWAP resets each day
    data["_date"] = data.index.date if hasattr(data.index, "date") else \
                    pd.to_datetime(data.index).date
    data["_cum_tv"] = data.groupby("_date").apply(
        lambda g: (g["tp"] * g["volume"]).cumsum()
    ).reset_index(level=0, drop=True)
    data["_cum_v"]  = data.groupby("_date")["volume"].cumsum()
    data["vwap"]    = data["_cum_tv"] / data["_cum_v"].replace(0, np.nan)

    # Weighted std dev for bands
    data["_dev2"]   = (data["tp"] - data["vwap"]) ** 2
    data["_cum_wdev2"] = data.groupby("_date").apply(
        lambda g: (g["_dev2"] * g["volume"]).cumsum()
    ).reset_index(level=0, drop=True)
    data["_std"]    = np.sqrt(data["_cum_wdev2"] / data["_cum_v"].replace(0, np.nan))

    last = data.iloc[-1]
    vwap_val = float(last["vwap"]) if not pd.isna(last["vwap"]) else None
    std_val  = float(last["_std"])  if not pd.isna(last["_std"])  else 0.0

    return {
        "vwap":   round(vwap_val, 2) if vwap_val else None,
        "upper1": round(vwap_val + std_val,     2) if vwap_val else None,
        "upper2": round(vwap_val + 2 * std_val, 2) if vwap_val else None,
        "lower1": round(vwap_val - std_val,     2) if vwap_val else None,
        "lower2": round(vwap_val - 2 * std_val, 2) if vwap_val else None,
        "std":    round(std_val, 2),
        "series": data["vwap"],
    }


def calculate_volume_profile(df: pd.DataFrame, n_bins: int = 10) -> dict:
    """
    Volume Profile: divides price range into bins and sums volume in each.
    Returns POC (Point of Control), VAH (Value Area High), VAL (Value Area Low).
    Value Area = bins containing 70% of total volume around the POC.
    """
    if df is None or len(df) < 5:
        return {"poc": None, "vah": None, "val": None, "bins": []}

    try:
        lo, hi  = float(df["low"].min()), float(df["high"].max())
        if hi <= lo:
            return {"poc": None, "vah": None, "val": None, "bins": []}

        edges   = np.linspace(lo, hi, n_bins + 1)
        centers = (edges[:-1] + edges[1:]) / 2
        vols    = np.zeros(n_bins)

        for _, row in df.iterrows():
            low_i  = np.searchsorted(edges, float(row["low"]),  side="right") - 1
            high_i = np.searchsorted(edges, float(row["high"]), side="left")
            low_i  = max(0, min(low_i,  n_bins - 1))
            high_i = max(0, min(high_i, n_bins - 1))
            span   = (high_i - low_i + 1) or 1
            vols[low_i:high_i + 1] += float(row["volume"]) / span

        poc_idx = int(np.argmax(vols))
        poc     = float(centers[poc_idx])

        total_vol  = vols.sum()
        target_vol = total_vol * 0.70
        acc_vol    = vols[poc_idx]
        lo_idx, hi_idx = poc_idx, poc_idx

        while acc_vol < target_vol and (lo_idx > 0 or hi_idx < n_bins - 1):
            lo_add = vols[lo_idx - 1] if lo_idx > 0 else -1
            hi_add = vols[hi_idx + 1] if hi_idx < n_bins - 1 else -1
            if lo_add >= hi_add and lo_idx > 0:
                lo_idx   -= 1
                acc_vol  += lo_add
            elif hi_idx < n_bins - 1:
                hi_idx   += 1
                acc_vol  += hi_add
            else:
                break

        bins = [{"price": round(float(c), 2), "volume": round(float(v), 0)}
                for c, v in zip(centers, vols)]

        return {
            "poc":  round(poc, 2),
            "vah":  round(float(centers[hi_idx]), 2),
            "val":  round(float(centers[lo_idx]), 2),
            "bins": bins,
        }
    except Exception as e:
        return {"poc": None, "vah": None, "val": None, "bins": [], "error": str(e)}


def analyze_institutional_activity(df: pd.DataFrame) -> dict:
    """
    Module 4 master function. Returns VWAP, Volume Profile, and
    institutional activity signals.
    """
    empty = {"current_vwap": 0.0, "price_vs_vwap_pct": 0.0,
             "poc": None, "vah": None, "val": None,
             "vwap_position": "Unknown", "summary": "Insufficient data."}

    if df is None or len(df) < 5:
        return empty

    try:
        vwap_data = calculate_vwap(df)
        vp_data   = calculate_volume_profile(df)
        curr_price = float(df["close"].iloc[-1])
        vwap_val   = vwap_data.get("vwap") or 0.0

        if vwap_val > 0:
            pct = (curr_price - vwap_val) / vwap_val * 100
            if   pct >  0.5: pos = "Well above VWAP (institutional buy zone)"
            elif pct >  0.0: pos = "Slightly above VWAP"
            elif pct > -0.5: pos = "Slightly below VWAP"
            else:             pos = "Below VWAP (institutional sell pressure)"
        else:
            pct = 0.0
            pos = "VWAP unavailable"

        # VWAP pullback signal: price touched lower1 and bounced up
        pullback_signal = False
        if vwap_data.get("lower1") and len(df) >= 3:
            low_recent   = float(df["low"].iloc[-3:].min())
            close_recent = float(df["close"].iloc[-1])
            pullback_signal = (low_recent  <= float(vwap_data["lower1"])
                               and close_recent > float(vwap_data["lower1"]))

        poc_v = vp_data.get("poc") or 0.0
        return {
            "current_vwap":       vwap_val,
            "price_vs_vwap_pct":  round(pct, 3),
            "vwap_upper1":        vwap_data.get("upper1"),
            "vwap_upper2":        vwap_data.get("upper2"),
            "vwap_lower1":        vwap_data.get("lower1"),
            "vwap_lower2":        vwap_data.get("lower2"),
            "poc":                vp_data.get("poc"),
            "vah":                vp_data.get("vah"),
            "val":                vp_data.get("val"),
            "vwap_position":      pos,
            "pullback_signal":    pullback_signal,
            "summary": (f"VWAP ₹{vwap_val:,.2f} | Price {'+' if pct>=0 else ''}{pct:.2f}% | "
                        f"POC ₹{poc_v:,.2f} | "
                        f"{'🔔 VWAP Pullback Signal!' if pullback_signal else pos}"),
        }
    except Exception as e:
        return {**empty, "summary": f"Institutional analysis error: {e}"}


# ══════════════════════════════════════════════════════════════════════════════
# MODULE 5 — TREND STRENGTH ENGINE
# ══════════════════════════════════════════════════════════════════════════════

def _calculate_rsi(df: pd.DataFrame, period: int = 14) -> float:
    delta = df["close"].diff()
    gain  = delta.where(delta > 0, 0.0).rolling(period).mean()
    loss  = (-delta.where(delta < 0, 0.0)).rolling(period).mean()
    rs    = gain / loss.replace(0, 1e-10)
    rsi   = 100 - 100 / (1 + rs)
    return float(rsi.iloc[-1]) if not rsi.empty else 50.0


def _calculate_adx_simple(df: pd.DataFrame, period: int = 14) -> float:
    try:
        from strategies import calculate_adx
        s = calculate_adx(df, period)
        return float(s.iloc[-1]) if not s.empty else 20.0
    except Exception:
        return 20.0


def calculate_trend_strength(df: pd.DataFrame,
                             module_results: dict | None = None) -> dict:
    """
    Composite 0–100 Bull Score across 5 equal-weight components (20 pts each).

    Component 1 — RSI Momentum   (trend direction via RSI level)
    Component 2 — ADX Strength   (trend intensity × direction)
    Component 3 — Volume         (participation confirmation)
    Component 4 — VWAP Position  (institutional alignment)
    Component 5 — Market Structure (HH/HL vs LH/LL from Module 1)
    """
    empty = {"bull_score": 50, "bear_score": 50, "label": "Neutral",
             "trend_health": "Stable", "components": {}, "summary": "Insufficient data."}

    if df is None or len(df) < 20:
        return empty

    comps = {}

    # 1. RSI Momentum
    rsi = _calculate_rsi(df)
    if   rsi >= 65: rsi_pts = 20
    elif rsi >= 55: rsi_pts = 15
    elif rsi >= 45: rsi_pts = 10
    elif rsi >= 35: rsi_pts =  5
    else:            rsi_pts =  0
    comps["RSI Momentum"] = {"value": round(rsi, 1), "points": rsi_pts, "unit": ""}

    # 2. ADX Strength × direction
    adx     = _calculate_adx_simple(df)
    ema9    = df["close"].ewm(span=9, adjust=False).mean()
    is_up   = float(df["close"].iloc[-1]) > float(ema9.iloc[-1])
    if   adx >= 35: adx_base = 20
    elif adx >= 25: adx_base = 15
    elif adx >= 20: adx_base = 10
    elif adx >= 15: adx_base =  5
    else:            adx_base =  3
    adx_pts = adx_base if is_up else (20 - adx_base)
    comps["ADX Strength"] = {"value": round(adx, 1), "points": adx_pts, "unit": ""}

    # 3. Volume Participation
    avg_vol   = float(df["volume"].rolling(14).mean().iloc[-1]) or 1
    curr_vol  = float(df["volume"].iloc[-1])
    vol_ratio = curr_vol / avg_vol
    if   vol_ratio >= 1.5: vol_pts = 20
    elif vol_ratio >= 1.2: vol_pts = 15
    elif vol_ratio >= 0.9: vol_pts = 10
    elif vol_ratio >= 0.7: vol_pts =  5
    else:                   vol_pts =  2
    comps["Volume"] = {"value": round(vol_ratio, 2), "points": vol_pts, "unit": "x avg"}

    # 4. VWAP Position
    if module_results and "institutional" in module_results:
        vwap_pct = module_results["institutional"].get("price_vs_vwap_pct", 0) or 0
    else:
        inst = analyze_institutional_activity(df)
        vwap_pct = inst.get("price_vs_vwap_pct", 0) or 0
    if   vwap_pct >  0.5: vwap_pts = 20
    elif vwap_pct >  0.0: vwap_pts = 15
    elif vwap_pct > -0.3: vwap_pts =  8
    elif vwap_pct > -0.7: vwap_pts =  4
    else:                  vwap_pts =  0
    comps["VWAP Position"] = {"value": round(vwap_pct, 2), "points": vwap_pts, "unit": "%"}

    # 5. Market Structure (Module 1)
    if module_results and "structure" in module_results:
        ms_score = module_results["structure"].get("score", 50)
    else:
        ms_score = analyze_market_structure(df).get("score", 50)
    ms_pts = int((ms_score / 100) * 20)
    comps["Market Structure"] = {"value": ms_score, "points": ms_pts, "unit": "/100"}

    bull_score = sum(c["points"] for c in comps.values())
    bear_score = 100 - bull_score

    if   bull_score >= 80: label = "Strong Bullish"
    elif bull_score >= 65: label = "Bullish"
    elif bull_score >= 50: label = "Neutral"
    elif bull_score >= 35: label = "Bearish"
    else:                   label = "Strong Bearish"

    # Trend health: compare current score to 3-bar-ago score proxy (ADX change)
    health = "Strengthening" if adx > 25 and is_up else \
             "Weakening"     if adx < 18 else "Stable"

    return {
        "bull_score":   bull_score,
        "bear_score":   bear_score,
        "label":        label,
        "trend_health": health,
        "components":   comps,
        "rsi":          round(rsi, 1),
        "adx":          round(adx, 1),
        "vol_ratio":    round(vol_ratio, 2),
        "summary": f"Trend: {label} ({bull_score}/100) — {health}. "
                   f"RSI {rsi:.0f} | ADX {adx:.0f} | Vol {vol_ratio:.1f}x",
    }


# ══════════════════════════════════════════════════════════════════════════════
# MODULE 6 — TRADE CONFIDENCE ENGINE
# ══════════════════════════════════════════════════════════════════════════════

def calculate_trade_confidence(df: pd.DataFrame,
                               option_type: str = "CE",
                               module_results: dict | None = None) -> dict:
    """
    5-factor Trade Confidence grid (+20 each = 100 max).

    Factor 1 — Trend   : Price vs VWAP alignment with option direction
    Factor 2 — OI      : Long/Short build-up confirming direction
    Factor 3 — Delta   : EMA momentum aligned with direction
    Factor 4 — Gamma   : ADX accelerating (momentum has fuel)
    Factor 5 — Breadth : Overall Trend Strength confirms direction

    Score Tiers:
    90–100 → Very High Probability
    70–89  → High Probability
    50–69  → Medium
    <50    → Avoid
    """
    is_ce    = option_type.upper() in ("CE", "CALL", "C")
    factors  = {}
    try:
        atr_series = df["close"].diff().abs().rolling(14).mean()
        atr = float(atr_series.iloc[-1]) if not atr_series.empty else 0
    except Exception:
        atr = 0

    # --- Factor 1: Trend (VWAP) ---
    # BUG FIX: For BOTH CE and PE we are BUYING the option.
    # CE BUY: want CE option ABOVE its VWAP (CE rising = NIFTY rising).
    # PE BUY: want PE option ABOVE its VWAP (PE rising = NIFTY falling).
    # Previous code used vwap_pct < 0 for PE which scored PE-declining as Trend=20 (WRONG).
    if module_results and "institutional" in module_results:
        vwap_pct = module_results["institutional"].get("price_vs_vwap_pct", 0) or 0
    else:
        inst = analyze_institutional_activity(df)
        vwap_pct = inst.get("price_vs_vwap_pct", 0) or 0

    trend_ok = vwap_pct > 0   # option price above its VWAP = option in uptrend (same for CE and PE)
    t_pts    = 20 if trend_ok else 0
    factors["Trend"] = {"points": t_pts, "pass": trend_ok,
                        "status": f"Option {'above' if vwap_pct>0 else 'below'} VWAP ({vwap_pct:+.2f}%)"}

    # --- Factor 2: OI ---
    # BUG FIX: For BOTH CE and PE we are BUYING the option.
    # Long Build-up = option price UP + volume UP = option buyers entering = GOOD for any option buy.
    # Previous code used Short Build-up=20 for PE which scored PE-sellers dominating as OI=20 (WRONG).
    if module_results and "oi" in module_results:
        oi = module_results["oi"]
    else:
        oi = analyze_oi_activity(df)
    act = oi.get("activity", "")
    oi_pts  = 20 if "Long Build-up" in act else 10 if "Short Covering" in act else 0
    oi_pass = "Long Build-up" in act or "Short Covering" in act
    factors["OI"] = {"points": oi_pts, "pass": oi_pass, "status": act}

    # --- Factor 3: Delta (EMA momentum) ---
    ema9  = df["close"].ewm(span=9,  adjust=False).mean()
    ema21 = df["close"].ewm(span=21, adjust=False).mean()
    close = float(df["close"].iloc[-1])
    above9  = close > float(ema9.iloc[-1])
    ema9_above21 = float(ema9.iloc[-1]) > float(ema21.iloc[-1])
    if is_ce:
        d_pts  = 20 if (above9 and ema9_above21) else 10 if above9 else 0
        d_pass = above9
        d_stat = "Price > EMA9 > EMA21" if (above9 and ema9_above21) else \
                 "Price > EMA9" if above9 else "Price < EMA9"
    else:
        d_pts  = 20 if (not above9 and not ema9_above21) else 10 if not above9 else 0
        d_pass = not above9
        d_stat = "Price < EMA9 < EMA21" if (not above9 and not ema9_above21) else \
                 "Price < EMA9" if not above9 else "Price > EMA9"
    factors["Delta"] = {"points": d_pts, "pass": d_pass, "status": d_stat}

    # --- Factor 4: Gamma (ADX accelerating) ---
    adx_s = None
    try:
        from strategies import calculate_adx
        adx_s = calculate_adx(df, 14)
    except Exception:
        pass
    if adx_s is not None and len(adx_s) >= 5:
        adx_now  = float(adx_s.iloc[-1])
        adx_prev = float(adx_s.iloc[-5])
        g_pass   = adx_now > adx_prev and adx_now > 20
        g_pts    = 20 if g_pass else 10 if adx_now > 20 else 0
        g_stat   = f"ADX {adx_now:.0f} {'↑' if g_pass else '→'} (Gamma {'rising' if g_pass else 'stable'})"
    else:
        g_pts, g_pass, g_stat = 10, False, "Insufficient data"
    factors["Gamma"] = {"points": g_pts, "pass": g_pass, "status": g_stat}

    # --- Factor 5: Breadth (Trend Strength) ---
    if module_results and "trend_strength" in module_results:
        bull = module_results["trend_strength"].get("bull_score", 50)
    else:
        bull = calculate_trend_strength(df).get("bull_score", 50)
    if is_ce:
        b_pts  = 20 if bull >= 70 else 15 if bull >= 55 else 5 if bull >= 45 else 0
        b_pass = bull >= 55
    else:
        b_pts  = 20 if bull <= 30 else 15 if bull <= 45 else 5 if bull <= 55 else 0
        b_pass = bull <= 45
    factors["Breadth"] = {"points": b_pts, "pass": b_pass,
                          "status": f"Trend Strength {bull}/100"}

    total = sum(f["points"] for f in factors.values())
    tier  = ("Very High Probability" if total >= 90 else
             "High Probability"      if total >= 70 else
             "Medium Probability"    if total >= 50 else "Avoid")

    return {
        "confidence":       total,
        "tier":             tier,
        "factors":          factors,
        "option_type":      option_type,
        "expected_5m":      round(atr * 0.3, 2),
        "expected_15m":     round(atr * 0.6, 2),
        "expected_30m":     round(atr * 1.0, 2),
        "atr":              round(atr, 2),
        "summary": f"{option_type} Confidence {total}/100 — {tier}. ATR ₹{atr:.2f}",
    }


# ══════════════════════════════════════════════════════════════════════════════
# MODULE 7 — SMART EXIT ENGINE
# ══════════════════════════════════════════════════════════════════════════════

def calculate_smart_trailing_stop(entry: float, current: float, atr: float,
                                  direction: str = "BUY",
                                  atr_mult: float = 1.5) -> dict:
    """
    Dynamic ATR-based trailing stop that tightens as profit grows.

    Tier 0 (<1×ATR profit)  : initial stop = entry ± 1.5×ATR
    Tier 1 (1–2×ATR profit) : stop moves to break-even + 0.5×ATR
    Tier 2 (2–3×ATR profit) : trail at current ± 0.8×ATR
    Tier 3 (>3×ATR profit)  : tight trail at current ± 0.5×ATR
    """
    if entry <= 0 or atr <= 0:
        return {"stop": 0.0, "tier": "Invalid", "profit_atr": 0.0, "profit_pct": 0.0}

    if direction.upper() == "BUY":
        profit_atr = (current - entry) / atr
        if   profit_atr >= 3.0: stop = current - 0.5  * atr; tier = "Tight trail (3×ATR)"
        elif profit_atr >= 2.0: stop = current - 0.8  * atr; tier = "Close trail (2×ATR)"
        elif profit_atr >= 1.0: stop = entry   + 0.5  * atr; tier = "Break-even+"
        else:                    stop = entry   - atr_mult * atr; tier = "Initial stop"
    else:
        profit_atr = (entry - current) / atr
        if   profit_atr >= 3.0: stop = current + 0.5  * atr; tier = "Tight trail (3×ATR)"
        elif profit_atr >= 2.0: stop = current + 0.8  * atr; tier = "Close trail (2×ATR)"
        elif profit_atr >= 1.0: stop = entry   - 0.5  * atr; tier = "Break-even+"
        else:                    stop = entry   + atr_mult * atr; tier = "Initial stop"

    return {
        "stop":       round(stop, 2),
        "tier":       tier,
        "profit_atr": round(profit_atr, 2),
        "profit_pct": round((current - entry) / entry * 100, 2) if entry > 0 else 0.0,
    }


def should_exit_trade(df: pd.DataFrame, entry_price: float,
                      trade_type: str = "BUY",
                      module_results: dict | None = None) -> dict:
    """
    Monitors 6 conditions; triggers exit when ≥3 fail.

    Conditions:
    1. ATR Stop         — dynamic trailing stop
    2. VWAP Break       — price crosses wrong side of VWAP
    3. Delta (Momentum) — EMA9 slope reversing
    4. Gamma Collapse   — ADX drops >5 from 10-bar peak
    5. Volume Dry-up    — current volume < 0.65× 10-bar avg
    6. OI Reversal      — volume pattern opposes trade direction
    """
    empty_cond = {"failing": False, "value": "—", "pass_label": "—", "fail_label": "—"}
    conditions: dict = {}
    curr = float(df["close"].iloc[-1]) if df is not None and len(df) > 0 else 0.0

    # ATR
    try:
        atr_s = df["close"].diff().abs().rolling(14).mean()
        atr   = float(atr_s.iloc[-1])
    except Exception:
        atr = 0.0

    stop_r  = calculate_smart_trailing_stop(entry_price, curr, atr, trade_type)
    stop_p  = stop_r["stop"]
    stp_hit = (curr <= stop_p) if trade_type == "BUY" else (curr >= stop_p)
    conditions["ATR Stop"] = {
        "failing":    stp_hit,
        "value":      f"₹{stop_p:,.2f} ({stop_r['tier']})",
        "pass_label": "Holding above stop",
        "fail_label": "Stop hit",
    }

    # VWAP Break
    if module_results and "institutional" in module_results:
        vwap_v = module_results["institutional"].get("current_vwap") or 0
    else:
        inst   = analyze_institutional_activity(df)
        vwap_v = inst.get("current_vwap") or 0
    vwap_fail = (curr < vwap_v * 0.999) if trade_type == "BUY" else (curr > vwap_v * 1.001)
    conditions["VWAP Break"] = {
        "failing":    vwap_fail,
        "value":      f"VWAP ₹{vwap_v:,.2f}",
        "pass_label": "Holding vs VWAP",
        "fail_label": f"VWAP {'breakdown' if trade_type=='BUY' else 'breakout'}",
    }

    # Delta (EMA9)
    ema9    = df["close"].ewm(span=9, adjust=False).mean()
    e9_now  = float(ema9.iloc[-1])
    e9_prev = float(ema9.iloc[-3]) if len(ema9) >= 3 else e9_now
    ema_dec = e9_now < e9_prev if trade_type == "BUY" else e9_now > e9_prev
    c_side  = curr < e9_now    if trade_type == "BUY" else curr > e9_now
    d_fail  = ema_dec and c_side
    conditions["Delta"] = {
        "failing":    d_fail,
        "value":      f"EMA9 ₹{e9_now:,.2f} {'↓' if ema_dec else '↑'}",
        "pass_label": "Momentum intact",
        "fail_label": "Momentum deteriorating",
    }

    # Gamma (ADX)
    adx_now = adx_peak = 20.0
    try:
        from strategies import calculate_adx
        adx_s    = calculate_adx(df, 14)
        adx_now  = float(adx_s.iloc[-1])
        adx_peak = float(adx_s.iloc[-10:].max()) if len(adx_s) >= 10 else adx_now
    except Exception:
        pass
    adx_drop = adx_peak - adx_now
    g_fail   = adx_drop > 5 and adx_now < 25
    conditions["Gamma"] = {
        "failing":    g_fail,
        "value":      f"ADX {adx_now:.1f} (peak {adx_peak:.1f})",
        "pass_label": "Momentum accelerating",
        "fail_label": f"Gamma collapsing (drop {adx_drop:.1f})",
    }

    # Volume
    avg_v  = float(df["volume"].rolling(10).mean().iloc[-1]) if len(df) >= 10 else 1.0
    cur_v  = float(df["volume"].iloc[-1])
    v_r    = cur_v / avg_v if avg_v > 0 else 1.0
    v_fail = v_r < 0.65
    conditions["Volume"] = {
        "failing":    v_fail,
        "value":      f"{v_r:.2f}× avg",
        "pass_label": f"Volume {v_r:.1f}× (healthy)",
        "fail_label": "Volume drying up",
    }

    # OI Reversal
    if module_results and "oi" in module_results:
        oi_act = module_results["oi"].get("activity", "")
    else:
        oi_act = analyze_oi_activity(df).get("activity", "")
    if trade_type == "BUY":
        oi_fail = oi_act in ("Short Build-up", "Long Unwinding", "Long Unwinding (mod)")
    else:
        oi_fail = oi_act in ("Long Build-up",  "Short Covering", "Long Build-up (mod)")
    conditions["OI Activity"] = {
        "failing":    oi_fail,
        "value":      oi_act,
        "pass_label": "OI confirming",
        "fail_label": "OI reversing",
    }

    failed = [k for k, v in conditions.items() if v["failing"]]
    n      = len(failed)
    exit_  = n >= 3

    return {
        "should_exit":      exit_,
        "conditions":       conditions,
        "conditions_failed": n,
        "failed_list":      failed,
        "stop_price":       stop_r["stop"],
        "trailing_tier":    stop_r["tier"],
        "profit_atr":       stop_r["profit_atr"],
        "reason": (f"EXIT — {', '.join(failed)} ({n}/6 failing)"
                   if exit_ else
                   f"HOLD — {n}/6 conditions failing" +
                   (f" [watch: {', '.join(failed)}]" if failed else "")),
        "summary": f"{'🚨 EXIT' if exit_ else '✅ HOLD'} | {n}/6 conditions failing",
    }


# ══════════════════════════════════════════════════════════════════════════════
# MASTER FUNCTION — runs all 7 modules in sequence
# ══════════════════════════════════════════════════════════════════════════════

def run_all_modules(df: pd.DataFrame,
                    spot_price:    float | None = None,
                    strike:        float | None = None,
                    days_to_expiry: int         = 7,
                    option_type:   str          = "CE",
                    entry_price:   float        = 0.0,
                    trade_type:    str          = "BUY") -> dict:
    """
    Pipeline that runs all 7 modules in dependency order and returns
    a single comprehensive market-intelligence report dict.

    Each module can reference earlier modules via `module_results`,
    avoiding redundant re-calculation.
    """
    results: dict = {}

    # Module 1 — Market Structure
    results["structure"] = analyze_market_structure(df)

    # Module 2 — OI Analytics
    results["oi"] = analyze_oi_activity(df)

    # Module 3 — Greeks (only if we have price/strike data)
    if spot_price and strike and spot_price > 0 and strike > 0:
        results["greeks"] = get_greeks_analysis(
            df, spot_price, strike, days_to_expiry, option_type
        )
    else:
        results["greeks"] = {"valid": False, "summary": "No spot/strike provided."}

    # Module 4 — Institutional (VWAP + Volume Profile)
    results["institutional"] = analyze_institutional_activity(df)

    # Module 5 — Trend Strength (uses Modules 1 & 4)
    results["trend_strength"] = calculate_trend_strength(df, results)

    # Module 6 — Trade Confidence (uses all above)
    results["confidence"] = calculate_trade_confidence(df, option_type, results)

    # Module 7 — Smart Exit (only meaningful when in a trade)
    if entry_price and entry_price > 0:
        results["exit"] = should_exit_trade(df, entry_price, trade_type, results)
    else:
        results["exit"] = {
            "should_exit": False, "conditions_failed": 0, "failed_list": [],
            "stop_price": 0, "trailing_tier": "No active trade",
            "summary": "No active trade — exit engine standby.",
            "conditions": {},
        }

    return results


# ══════════════════════════════════════════════════════════════════════════════
# MODULE 8 — ALERT HEALTH ENGINE
# Answers: "Is the reason for entry still valid RIGHT NOW?"
# Scores 5 parameters (0-20 each) vs their state at entry.
# ══════════════════════════════════════════════════════════════════════════════

def capture_market_snapshot(df: pd.DataFrame,
                             live_price: float | None = None,
                             label: str = "") -> dict:
    """
    Freeze the current market state into a snapshot dict.
    Call this at alert entry time; store in the alert record.
    """
    if df is None or len(df) < 14:
        return {}

    try:
        close    = float(live_price or df["close"].iloc[-1])
        avg_vol  = float(df["volume"].rolling(14).mean().iloc[-1]) or 1
        curr_vol = float(df["volume"].iloc[-1])
        ema9     = float(df["close"].ewm(span=9,  adjust=False).mean().iloc[-1])
        ema21    = float(df["close"].ewm(span=21, adjust=False).mean().iloc[-1])
        oi       = analyze_oi_activity(df)
        adx      = _calculate_adx_simple(df)
        atr_s    = df["close"].diff().abs().rolling(14).mean()
        atr      = float(atr_s.iloc[-1]) if not atr_s.empty else 0

        # VWAP
        tp       = (df["high"] + df["low"] + df["close"]) / 3
        _vol_sum = df["volume"].cumsum().iloc[-1]
        vwap     = (float((tp * df["volume"]).cumsum().iloc[-1] / _vol_sum)
                    if _vol_sum > 0 else float(df["close"].iloc[-1]))

        return {
            "label":          label,
            "timestamp":      datetime.now().isoformat(),
            "price":          close,
            "ema9":           ema9,
            "ema21":          ema21,
            "vol_ratio":      round(curr_vol / avg_vol, 3),
            "curr_vol":       curr_vol,
            "avg_vol":        avg_vol,
            "oi_activity":    oi.get("activity", "Unknown"),
            "oi_score":       oi.get("oi_score", 50),
            "adx":            round(adx, 2),
            "atr":            round(atr, 2),
            "vwap":           round(vwap, 2),
            "above_vwap":     close > vwap,
            "price_vs_ema9_pct": round((close - ema9) / ema9 * 100, 3),
        }
    except Exception as e:
        return {"error": str(e)}


def calculate_alert_health(entry_snap: dict,
                            current_df: pd.DataFrame,
                            trade_type: str = "BUY",
                            live_price: float | None = None) -> dict:
    """
    Scores the current health of an open alert (0–100) by comparing 5
    parameters against their state at entry.

    Factor      Max     BUY wins when …
    ─────────────────────────────────────────────────────────
    Price         20    current > entry (price confirming)
    Volume        20    vol_ratio still above entry vol_ratio
    OI Activity   20    still long build-up / short covering
    Delta         20    EMA9 slope still upward, price > EMA9
    Gamma         20    ADX still rising or holding above 25
    ─────────────────────────────────────────────────────────
    For SELL (PE) all directional comparisons are inverted.
    """
    _e    = entry_snap
    is_buy = trade_type.upper() in ("BUY", "CE")
    zero  = {"health": 0, "status": "No Data", "status_icon": "⚫",
             "factors": {}, "degraded": [], "entry_snap": _e, "action": "HOLD"}

    if not _e or current_df is None or len(current_df) < 14:
        return zero

    try:
        curr_price = float(live_price or current_df["close"].iloc[-1])
        entry_price = float(_e.get("price", curr_price))
        avg_vol  = float(current_df["volume"].rolling(14).mean().iloc[-1]) or 1
        curr_vol = float(current_df["volume"].iloc[-1])
        vol_ratio = curr_vol / avg_vol
        ema9  = float(current_df["close"].ewm(span=9,  adjust=False).mean().iloc[-1])
        ema21 = float(current_df["close"].ewm(span=21, adjust=False).mean().iloc[-1])
        adx   = _calculate_adx_simple(current_df)
        oi    = analyze_oi_activity(current_df)

        entry_vol_ratio = float(_e.get("vol_ratio", 1.0))
        entry_adx       = float(_e.get("adx", adx))
        entry_oi_score  = float(_e.get("oi_score", 50))
        entry_above_vwap = bool(_e.get("above_vwap", True))

        factors: dict = {}

        # ── Factor 1: Price (0-20) ────────────────────────────────────────────
        if is_buy:
            price_chg_pct = (curr_price - entry_price) / entry_price * 100
            if   price_chg_pct >  1.0: p_pts = 20; p_st = f"Price +{price_chg_pct:.1f}% ✅"
            elif price_chg_pct >  0.0: p_pts = 15; p_st = f"Price +{price_chg_pct:.1f}% (holding)"
            elif price_chg_pct > -0.5: p_pts = 10; p_st = f"Price {price_chg_pct:.1f}% (slight pull)"
            elif price_chg_pct > -2.0: p_pts =  5; p_st = f"Price {price_chg_pct:.1f}% ⚠"
            else:                       p_pts =  0; p_st = f"Price {price_chg_pct:.1f}% ❌ fading"
        else:
            price_chg_pct = (entry_price - curr_price) / entry_price * 100
            if   price_chg_pct >  1.0: p_pts = 20; p_st = f"Price −{price_chg_pct:.1f}% ✅"
            elif price_chg_pct >  0.0: p_pts = 15; p_st = f"Price −{price_chg_pct:.1f}% (holding)"
            elif price_chg_pct > -0.5: p_pts = 10; p_st = f"Price flat ⚠"
            elif price_chg_pct > -2.0: p_pts =  5; p_st = f"Price +{abs(price_chg_pct):.1f}% ⚠"
            else:                       p_pts =  0; p_st = f"Price +{abs(price_chg_pct):.1f}% ❌ reversing"
        factors["Price"] = {"points": p_pts, "status": p_st, "failing": p_pts < 10}

        # ── Factor 2: Volume (0-20) ───────────────────────────────────────────
        vol_vs_entry = vol_ratio / entry_vol_ratio if entry_vol_ratio > 0 else 1.0
        if   vol_ratio >= 1.3:              v_pts = 20; v_st = f"Vol {vol_ratio:.1f}× avg 🔥"
        elif vol_ratio >= 1.0:              v_pts = 15; v_st = f"Vol {vol_ratio:.1f}× avg ✅"
        elif vol_ratio >= 0.8:              v_pts = 10; v_st = f"Current Vol {vol_ratio:.1f}× (normal)"
        elif vol_ratio >= 0.65:             v_pts =  5; v_st = f"Current Vol {vol_ratio:.1f}× (below avg)"
        else:                               v_pts =  0; v_st = f"Current Vol {vol_ratio:.1f}× (very weak)"
        factors["Volume"] = {"points": v_pts, "status": v_st, "failing": v_pts < 10}

        # ── Factor 3: OI Activity (0-20) ──────────────────────────────────────
        oi_act  = oi.get("activity", "Unknown")
        oi_scr  = oi.get("oi_score", 50)
        oi_drop = entry_oi_score - oi_scr
        if is_buy:
            if   "Long Build-up" in oi_act:   o_pts = 20; o_st = f"OI: {oi_act} ✅"
            elif "Short Covering" in oi_act:  o_pts = 13; o_st = f"OI: {oi_act} (weak bull)"
            elif oi_drop > 20:                o_pts =  4; o_st = f"OI: {oi_act} ⚠ shifted"
            elif "Short Build-up" in oi_act:  o_pts =  0; o_st = f"OI: {oi_act} ❌ bearish OI"
            else:                              o_pts =  8; o_st = f"OI: {oi_act}"
        else:
            if   "Short Build-up" in oi_act:  o_pts = 20; o_st = f"OI: {oi_act} ✅"
            elif "Long Unwinding"  in oi_act: o_pts = 13; o_st = f"OI: {oi_act} (weak bear)"
            elif oi_drop < -20:               o_pts =  4; o_st = f"OI: {oi_act} ⚠ shifted"
            elif "Long Build-up" in oi_act:   o_pts =  0; o_st = f"OI: {oi_act} ❌ bullish OI"
            else:                              o_pts =  8; o_st = f"OI: {oi_act}"
        factors["OI"] = {"points": o_pts, "status": o_st, "failing": o_pts < 8}

        # ── Factor 4: Delta / Momentum (0-20) ────────────────────────────────
        above9 = curr_price > ema9
        ema9_slope = ema9 > float(current_df["close"].ewm(span=9, adjust=False).mean().iloc[-3]) \
                     if len(current_df) >= 3 else True
        if is_buy:
            if   above9 and ema9_slope:  d_pts = 20; d_st = "Delta ↑ EMA9 rising ✅"
            elif above9:                  d_pts = 13; d_st = "Delta flat — above EMA9"
            elif ema9_slope:              d_pts =  7; d_st = "Delta ⚠ below EMA9"
            else:                         d_pts =  0; d_st = "Delta ❌ EMA9 falling"
        else:
            not_above9 = not above9
            ema9_falling = not ema9_slope
            if   not_above9 and ema9_falling: d_pts = 20; d_st = "Delta ↓ EMA9 falling ✅"
            elif not_above9:                   d_pts = 13; d_st = "Delta flat — below EMA9"
            elif ema9_falling:                 d_pts =  7; d_st = "Delta ⚠ above EMA9"
            else:                              d_pts =  0; d_st = "Delta ❌ EMA9 rising"
        factors["Delta"] = {"points": d_pts, "status": d_st, "failing": d_pts < 10}

        # ── Factor 5: Gamma / ADX (0-20) ─────────────────────────────────────
        adx_drop = entry_adx - adx
        if   adx >= 30 and adx > entry_adx - 2:  g_pts = 20; g_st = f"Gamma 🔥 ADX {adx:.0f}"
        elif adx >= 25:                            g_pts = 15; g_st = f"Gamma ✅ ADX {adx:.0f}"
        elif adx >= 20 and adx_drop < 5:          g_pts = 10; g_st = f"Gamma OK ADX {adx:.0f}"
        elif adx_drop > 8:                         g_pts =  3; g_st = f"Gamma ❌ ADX drop {adx_drop:.0f}"
        elif adx < 15:                             g_pts =  2; g_st = f"Gamma ⚠ ADX {adx:.0f}"
        else:                                      g_pts =  7; g_st = f"Gamma ~ ADX {adx:.0f}"
        factors["Gamma"] = {"points": g_pts, "status": g_st, "failing": g_pts < 10}

        # ── Aggregate ─────────────────────────────────────────────────────────
        health    = sum(f["points"] for f in factors.values())
        degraded  = [k for k, v in factors.items() if v["failing"]]

        if   health >= 80: status = "Healthy";           icon = "🟢"; action = "HOLD"
        elif health >= 60: status = "Watch";              icon = "🟡"; action = "HOLD"
        elif health >= 45: status = "Weakening";         icon = "🟠"; action = "Trail Stop"
        elif health >= 25: status = "Exit Recommended";  icon = "🔴"; action = "Exit Now"
        else:               status = "Exit Immediately"; icon = "⛔"; action = "Exit Now"

        return {
            "health":      health,
            "status":      status,
            "status_icon": icon,
            "action":      action,
            "factors":     factors,
            "degraded":    degraded,
            "entry_snap":  _e,
            "current_adx": adx,
            "current_vol_ratio": round(vol_ratio, 2),
            "summary":     f"{icon} {status} ({health}/100) — {', '.join(degraded) if degraded else 'all factors OK'}",
        }
    except Exception as ex:
        return {**zero, "error": str(ex)}


# ══════════════════════════════════════════════════════════════════════════════
# MODULE 9 — TRADE DNA ENGINE
# Compares CURRENT market with the market at ENTRY, dimension by dimension.
# ══════════════════════════════════════════════════════════════════════════════

def compare_trade_dna(entry_snap: dict,
                       current_snap: dict,
                       trade_type: str = "BUY") -> dict:
    """
    Takes two market snapshots (from capture_market_snapshot) and returns
    a structured diff: what has strengthened, what has weakened, what has reversed.
    """
    if not entry_snap or not current_snap:
        return {"dimensions": {}, "net_change": 0, "story_intact": True}

    is_buy = trade_type.upper() in ("BUY", "CE")
    dims: dict = {}

    def _delta(key: str, invert: bool = False):
        e = float(entry_snap.get(key, 0) or 0)
        c = float(current_snap.get(key, 0) or 0)
        chg = c - e
        if invert:
            chg = -chg
        return {"entry": e, "current": c, "change": round(chg, 4)}

    # 1. Price momentum
    pd_ = _delta("price", invert=not is_buy)
    dims["Price Momentum"] = {
        **pd_,
        "healthy": pd_["change"] > 0,
        "label":   "Advancing" if pd_["change"] > 0 else "Retreating",
    }

    # 2. Volume participation
    vd = _delta("vol_ratio")
    dims["Volume"] = {
        **vd,
        "healthy": float(current_snap.get("vol_ratio", 1)) > 0.9,
        "label":   "Active" if float(current_snap.get("vol_ratio", 1)) > 1.0 else
                   "Drying"  if float(current_snap.get("vol_ratio", 1)) < 0.75 else "Normal",
    }

    # 3. OI momentum
    oi_e = float(entry_snap.get("oi_score", 50))
    oi_c = float(current_snap.get("oi_score", 50))
    dims["OI"] = {
        "entry": oi_e, "current": oi_c, "change": round(oi_c - oi_e, 1),
        "healthy": (oi_c >= 60 if is_buy else oi_c <= 40),
        "label":   current_snap.get("oi_activity", "Unknown"),
    }

    # 4. ADX / momentum energy
    ad = _delta("adx")
    dims["Momentum (ADX)"] = {
        **ad,
        "healthy": float(current_snap.get("adx", 20)) > 20,
        "label":   "Strengthening" if ad["change"] > 2 else
                   "Collapsing"    if ad["change"] < -5 else "Stable",
    }

    # 5. VWAP alignment
    ev = bool(entry_snap.get("above_vwap", True))
    cv = bool(current_snap.get("above_vwap", True))
    vwap_ok = (cv if is_buy else not cv)
    dims["VWAP"] = {
        "entry":   "Above" if ev else "Below",
        "current": "Above" if cv else "Below",
        "healthy": vwap_ok,
        "label":   "Holding" if (ev == cv) else ("Lost" if is_buy and not cv else "Recovered"),
    }

    # 6. EMA alignment
    ee = float(entry_snap.get("price_vs_ema9_pct", 0))
    ce_ = float(current_snap.get("price_vs_ema9_pct", 0))
    dims["EMA9 Alignment"] = {
        "entry": ee, "current": ce_, "change": round(ce_ - ee, 3),
        "healthy": (ce_ > 0 if is_buy else ce_ < 0),
        "label":   "Above EMA9" if ce_ > 0 else "Below EMA9",
    }

    healthy_count = sum(1 for d in dims.values() if d.get("healthy"))
    total_dims    = len(dims)
    story_intact  = healthy_count >= (total_dims * 0.6)   # ≥60% of factors healthy

    # Net momentum: weighted score change
    net_change = round(
        (dims["Price Momentum"]["change"] / max(abs(float(entry_snap.get("price",1))),1)) * 1000
        + dims["Volume"]["change"] * 10
        + dims["OI"]["change"] * 0.5
        + dims["Momentum (ADX)"]["change"] * 2
        , 2
    )

    return {
        "dimensions":    dims,
        "healthy_count": healthy_count,
        "total_dims":    total_dims,
        "story_intact":  story_intact,
        "net_change":    net_change,
        "summary": f"{healthy_count}/{total_dims} dimensions healthy — "
                   f"{'Story intact ✅' if story_intact else 'Story broken ❌'}",
    }


# ══════════════════════════════════════════════════════════════════════════════
# MODULE 10 — NARRATIVE INTELLIGENCE ENGINE
# Converts market data into plain-English trade status reports.
# ══════════════════════════════════════════════════════════════════════════════

# Narrative templates
_ENTRY_REASONS_BUY = {
    "Long Build-up":  "✅ Long Build-up — OI rising with price, fresh buyers entering",
    "Short Covering": "✅ Short Covering — bears exiting, upward pressure building",
    "above_vwap":     "✅ VWAP Breakout — price above institutional VWAP level",
    "vol_surge":      "✅ Volume Surge — {vol:.1f}× avg, strong participation",
    "ema_align":      "✅ EMA Alignment — price above EMA9 > EMA21, momentum up",
    "adx_strong":     "✅ ADX {adx:.0f} — strong trend energy confirmed",
}
_ENTRY_REASONS_SELL = {
    "Short Build-up":  "✅ Short Build-up — OI rising with price falling, fresh shorts",
    "Long Unwinding":  "✅ Long Unwinding — bulls exiting, downward pressure",
    "below_vwap":      "✅ VWAP Breakdown — price below institutional VWAP level",
    "vol_surge":       "✅ Volume Surge — {vol:.1f}× avg, strong participation",
    "ema_bearish":     "✅ EMA Bearish — price below EMA9 < EMA21, momentum down",
    "adx_strong":      "✅ ADX {adx:.0f} — strong trend energy confirmed",
}

_STATUS_LINES = {
    "vol_ok":       "✅ Volume {vol:.1f}× avg — buyers/sellers still active",
    "vol_warn":     "⚠️  Volume drying to {vol:.1f}× avg — participation fading",
    "vol_fail":     "❌ Volume collapsed to {vol:.1f}× avg — conviction lost",
    "oi_ok":        "✅ {oi_act} — OI confirming direction",
    "oi_warn":      "⚠️  OI activity shifted to {oi_act}",
    "oi_fail":      "❌ OI reversed — {oi_act} detected",
    "delta_ok":     "✅ Delta intact — price holding EMA9 alignment",
    "delta_warn":   "⚠️  Delta weakening — price losing EMA9 support",
    "delta_fail":   "❌ Delta collapsed — price broke below EMA9",
    "gamma_ok":     "✅ Gamma expanding — ADX {adx:.0f}, momentum building",
    "gamma_warn":   "⚠️  Gamma slowing — ADX {adx:.0f}, momentum plateauing",
    "gamma_fail":   "❌ Gamma contraction — ADX {adx:.0f} falling sharply",
    "vwap_ok":      "✅ VWAP holding — price above institutional floor",
    "vwap_fail":    "❌ VWAP break — price lost institutional support",
    "price_new_hi": "✅ Price making new highs — momentum confirmed",
    "price_stall":  "⚠️  Price failing to make new highs — momentum stalling",
    "price_pullbk": "❌ Price pulled back below entry — thesis failing",
}

_ACTION_MAP = {
    "Healthy":           ("Hold — trade progressing normally", "Low"),
    "Watch":             ("Watch — trail stop to entry", "Low-Medium"),
    "Weakening":         ("Trail Stop to Cost — reduce risk", "Medium"),
    "Exit Recommended":  ("Exit Trade — story has changed", "High"),
    "Exit Immediately":  ("Exit NOW — risk too high", "Critical"),
}

_REVERSAL_PROB = {
    "Healthy":           (8,  30),   # (min%, max%)
    "Watch":             (25, 50),
    "Weakening":         (45, 65),
    "Exit Recommended":  (60, 80),
    "Exit Immediately":  (75, 95),
}


def generate_trade_narrative(health_result: dict,
                              dna_compare:  dict,
                              entry_snap:   dict,
                              trade_type:   str = "BUY") -> dict:
    """
    Converts Module 8 + 9 results into a structured natural-language narrative
    for display in the Alert Health popup / card.

    Returns
    -------
    {
      health          : int (0–100)
      status          : str
      status_icon     : str
      entry_reasons   : list[str]   — WHY was the trade entered
      current_status  : list[str]   — what is each factor doing NOW
      suggested_action: str
      risk_level      : str
      reversal_prob   : int (%)
      expected_move   : float (ATR-based)
      summary_line    : str          — one-line dashboard caption
    }
    """
    health    = int(health_result.get("health", 50))
    status    = health_result.get("status", "Watch")
    icon      = health_result.get("status_icon", "🟡")
    factors   = health_result.get("factors", {})
    is_buy    = trade_type.upper() in ("BUY", "CE")

    # ── Entry reasons (reconstruct from entry snapshot) ───────────────────────
    entry_reasons: list[str] = []
    oi_e  = entry_snap.get("oi_activity", "")
    vol_e = float(entry_snap.get("vol_ratio", 1.0))
    adx_e = float(entry_snap.get("adx", 20))

    if is_buy:
        if "Long Build-up" in oi_e:
            entry_reasons.append("✅ Long Build-up — OI rising, fresh long positions at entry")
        elif "Short Covering" in oi_e:
            entry_reasons.append("✅ Short Covering — bears exiting, upside pressure at entry")
        if bool(entry_snap.get("above_vwap")):
            entry_reasons.append("✅ VWAP Breakout — price above institutional level at entry")
        if vol_e >= 1.2:
            entry_reasons.append(f"✅ Volume Surge — {vol_e:.1f}× avg, strong participation at entry")
        if adx_e >= 25:
            entry_reasons.append(f"✅ ADX {adx_e:.0f} — strong trend momentum at entry")
        if float(entry_snap.get("price_vs_ema9_pct", 0)) > 0:
            entry_reasons.append("✅ EMA9 Alignment — price above EMA9 at entry")
    else:
        if "Short Build-up" in oi_e:
            entry_reasons.append("✅ Short Build-up — fresh shorts entering, bearish OI at entry")
        elif "Long Unwinding" in oi_e:
            entry_reasons.append("✅ Long Unwinding — bulls exiting, downside pressure at entry")
        if not bool(entry_snap.get("above_vwap")):
            entry_reasons.append("✅ VWAP Breakdown — price below institutional level at entry")
        if vol_e >= 1.2:
            entry_reasons.append(f"✅ Volume Surge — {vol_e:.1f}× avg participation at entry")
        if adx_e >= 25:
            entry_reasons.append(f"✅ ADX {adx_e:.0f} — strong trend at entry")
        if float(entry_snap.get("price_vs_ema9_pct", 0)) < 0:
            entry_reasons.append("✅ EMA9 Bearish — price below EMA9 at entry")

    if not entry_reasons:
        entry_reasons.append("✅ Multi-strategy consensus triggered at entry")

    # ── Current status lines (from Module 8 factor scores) ───────────────────
    current_status: list[str] = []
    dims = dna_compare.get("dimensions", {})

    vol_now = float(health_result.get("current_vol_ratio", 1.0))
    adx_now = float(health_result.get("current_adx", 20))
    f_price = factors.get("Price", {})
    f_vol   = factors.get("Volume", {})
    f_oi    = factors.get("OI", {})
    f_delta = factors.get("Delta", {})
    f_gamma = factors.get("Gamma", {})

    current_status.append(f_price.get("status", "Price: unknown"))
    current_status.append(f_vol.get(  "status", "Volume: unknown"))
    current_status.append(f_oi.get(   "status", "OI: unknown"))
    current_status.append(f_delta.get("status", "Delta: unknown"))
    current_status.append(f_gamma.get("status", "Gamma: unknown"))

    # VWAP status
    vwap_dim = dims.get("VWAP", {})
    if vwap_dim:
        vwap_ok = vwap_dim.get("healthy", True)
        if vwap_ok:
            current_status.append("✅ VWAP holding — institutional support intact")
        else:
            current_status.append("❌ VWAP broken — institutional floor lost")

    # New high check (from DNA compare)
    price_dim = dims.get("Price Momentum", {})
    if price_dim:
        if price_dim.get("healthy") and float(price_dim.get("change", 0)) > 0.005:
            current_status.append("✅ Price making new highs — momentum confirmed")
        elif not price_dim.get("healthy"):
            current_status.append("⚠️  Price failing to advance — momentum stalling")

    # ── Suggested action + risk ───────────────────────────────────────────────
    suggested_action, risk_level = _ACTION_MAP.get(status, ("Monitor", "Medium"))

    # ── Reversal probability (heuristic) ─────────────────────────────────────
    r_min, r_max = _REVERSAL_PROB.get(status, (30, 60))
    degraded_frac = len(health_result.get("degraded", [])) / max(len(factors), 1)
    rev_prob = int(r_min + (r_max - r_min) * degraded_frac)

    # ── Confidence drift ─────────────────────────────────────────────────────
    # Original entry confidence was ~88% (high consensus assumed)
    entry_conf  = 88
    curr_conf   = int(entry_conf * health / 100)
    conf_change = curr_conf - entry_conf

    return {
        "health":           health,
        "status":           status,
        "status_icon":      icon,
        "entry_reasons":    entry_reasons,
        "current_status":   current_status,
        "suggested_action": suggested_action,
        "risk_level":       risk_level,
        "reversal_prob":    rev_prob,
        "confidence_now":   curr_conf,
        "confidence_drift": conf_change,
        "story_intact":     dna_compare.get("story_intact", True),
        "summary_line": (
            f"{icon} Trade Health {health}/100 — {status} | "
            f"Rev. Prob. {rev_prob}% | {suggested_action}"
        ),
    }


def run_tmis(entry_snapshot: dict,
             current_df:     pd.DataFrame,
             live_price:     float | None = None,
             trade_type:     str = "BUY") -> dict:
    """
    Trade Management Intelligence System.
    Runs Module 8 (Health) + Module 9 (DNA Compare) + Module 10 (Narrative)
    and returns the complete TMIS report for one open trade.
    """
    # Module 8
    health = calculate_alert_health(entry_snapshot, current_df, trade_type, live_price)

    # Module 9 — need a current snapshot for DNA compare
    current_snap = capture_market_snapshot(current_df, live_price)
    dna_compare  = compare_trade_dna(entry_snapshot, current_snap, trade_type)

    # Module 10
    narrative    = generate_trade_narrative(health, dna_compare, entry_snapshot, trade_type)

    return {
        "health":    health,
        "dna":       dna_compare,
        "narrative": narrative,
        "action":    health.get("action", "HOLD"),
        "exit_now":  health.get("action") == "Exit Now",
    }


# ══════════════════════════════════════════════════════════════════════════════
# MODULE 11 — TREND ENERGY ENGINE  (Sideways Market Killer)
# "Most bad CE/PE entries happen in sideways markets. Kill them here."
# ══════════════════════════════════════════════════════════════════════════════

def calculate_trend_energy(df: pd.DataFrame) -> dict:
    """
    Scores current market trend energy 0–100 across 4 components (25 pts each).

    Score   Meaning
    ────────────────────────────────────────────────
    80–100  Strong Trend  → Trade
    60–80   Trending      → Trade with normal SL
    40–60   Weak Trend    → Reduce position / caution
    < 40    Sideways      → BLOCK CE/PE entry entirely

    Components
    1. ADX level + direction        (0–25)
    2. ATR expansion vs 20-bar avg  (0–25)
    3. Volume expansion             (0–25)
    4. Price Rate of Change (ROC)   (0–25)
    """
    empty = {
        "energy": 30, "label": "Sideways", "block_entry": True,
        "components": {}, "summary": "Insufficient data — assuming sideways."
    }
    if df is None or len(df) < 22:
        return empty

    try:
        close  = df["close"]
        high   = df["high"]
        low    = df["low"]
        volume = df["volume"]

        # ── Component 1: ADX ─────────────────────────────────────────────────
        adx_v   = _calculate_adx_simple(df)
        adx_now = adx_v

        # Is ADX rising? (trend building)
        try:
            from strategies import calculate_adx
            adx_series = calculate_adx(df, 14)
            adx_now    = float(adx_series.iloc[-1])
            adx_5ago   = float(adx_series.iloc[-5]) if len(adx_series) >= 5 else adx_now
            adx_rising = adx_now > adx_5ago
        except Exception:
            adx_rising = False

        if   adx_now >= 35: adx_pts = 25
        elif adx_now >= 28: adx_pts = 20 + (5 if adx_rising else 0)
        elif adx_now >= 22: adx_pts = 15 + (3 if adx_rising else 0)
        elif adx_now >= 17: adx_pts = 10
        elif adx_now >= 12: adx_pts =  5
        else:                adx_pts =  2

        # ── Component 2: ATR expansion ────────────────────────────────────────
        tr_series = pd.concat([
            high - low,
            (high - close.shift(1)).abs(),
            (low  - close.shift(1)).abs()
        ], axis=1).max(axis=1)
        atr_now  = float(tr_series.rolling(5).mean().iloc[-1])
        atr_base = float(tr_series.rolling(20).mean().iloc[-1])
        atr_ratio = atr_now / atr_base if atr_base > 0 else 1.0

        if   atr_ratio >= 1.5: atr_pts = 25
        elif atr_ratio >= 1.2: atr_pts = 20
        elif atr_ratio >= 1.0: atr_pts = 15
        elif atr_ratio >= 0.8: atr_pts = 10
        elif atr_ratio >= 0.6: atr_pts =  5
        else:                   atr_pts =  2

        # ── Component 3: Volume expansion ─────────────────────────────────────
        vol_now  = float(volume.iloc[-3:].mean())
        vol_base = float(volume.rolling(20).mean().iloc[-1]) or 1
        vol_r    = vol_now / vol_base

        if   vol_r >= 1.5: vol_pts = 25
        elif vol_r >= 1.2: vol_pts = 20
        elif vol_r >= 1.0: vol_pts = 15
        elif vol_r >= 0.8: vol_pts = 10
        elif vol_r >= 0.6: vol_pts =  5
        else:               vol_pts =  2

        # ── Component 4: Price Rate of Change (ROC) ───────────────────────────
        roc_5  = abs(float(close.iloc[-1] - close.iloc[-5])) / float(close.iloc[-5]) * 100 \
                 if len(close) >= 5 else 0
        roc_10 = abs(float(close.iloc[-1] - close.iloc[-10])) / float(close.iloc[-10]) * 100 \
                 if len(close) >= 10 else 0
        roc    = (roc_5 + roc_10) / 2

        if   roc >= 2.0: roc_pts = 25
        elif roc >= 1.2: roc_pts = 20
        elif roc >= 0.7: roc_pts = 15
        elif roc >= 0.3: roc_pts = 10
        elif roc >= 0.1: roc_pts =  5
        else:             roc_pts =  2

        energy = adx_pts + atr_pts + vol_pts + roc_pts

        if   energy >= 80: label = "Strong Trend";  block = False
        elif energy >= 60: label = "Trending";       block = False
        elif energy >= 40: label = "Weak Trend";     block = False
        else:               label = "Sideways";       block = True

        comps = {
            "ADX":    {"points": adx_pts, "value": round(adx_now,1), "rising": adx_rising},
            "ATR":    {"points": atr_pts, "value": round(atr_ratio,2), "unit": "×avg"},
            "Volume": {"points": vol_pts, "value": round(vol_r,2),    "unit": "×avg"},
            "ROC":    {"points": roc_pts, "value": round(roc,3),       "unit": "%"},
        }

        return {
            "energy":       energy,
            "label":        label,
            "block_entry":  block,
            "components":   comps,
            "adx":          round(adx_now, 1),
            "atr_ratio":    round(atr_ratio, 2),
            "vol_ratio":    round(vol_r, 2),
            "roc":          round(roc, 3),
            "summary": (
                f"{'🚫 SIDEWAYS' if block else '✅ Trending'} — "
                f"Trend Energy {energy}/100 ({label}) | "
                f"ADX {adx_now:.0f} | ATR {atr_ratio:.2f}× | "
                f"Vol {vol_r:.1f}× | ROC {roc:.2f}%"
            ),
        }
    except Exception as e:
        return {**empty, "summary": f"Trend energy error: {e}"}


# ══════════════════════════════════════════════════════════════════════════════
# MODULE 12 — SIGNAL DEGRADATION ENGINE  (Momentum Decay Score)
# Detects trade dying BEFORE health score drops — using slopes not levels.
# ══════════════════════════════════════════════════════════════════════════════

def calculate_momentum_decay(df: pd.DataFrame, lookback: int = 5) -> dict:
    """
    Tracks the SLOPE (rate of change) of key momentum parameters.
    A slope falling = decay. A slope rising = momentum intact.

    Returns decay_score 0–100 where 100 = fully decayed (exit signal).

    Parameters tracked (each 0–25):
    1. EMA9 slope    (Delta proxy)
    2. ADX slope     (Gamma / trend acceleration)
    3. Volume slope  (OI / participation)
    4. Price momentum slope (ROC slope)
    """
    empty = {"decay_score": 0, "label": "Normal", "components": {},
             "exit_signal": False, "summary": "Insufficient data."}
    if df is None or len(df) < lookback + 3:
        return empty

    try:
        close  = df["close"]
        volume = df["volume"]

        # Helper: slope = (value_now - value_N_bars_ago) / N  (normalised)
        def _slope(series: pd.Series, n: int) -> float:
            if len(series) < n + 1:
                return 0.0
            v_now  = float(series.iloc[-1])
            v_prev = float(series.iloc[-n])
            base   = abs(v_prev) if abs(v_prev) > 1e-9 else 1.0
            return (v_now - v_prev) / base * 100  # % change per N bars

        # ── Slope 1: EMA9 (Delta) ─────────────────────────────────────────────
        ema9     = close.ewm(span=9, adjust=False).mean()
        ema_slope = _slope(ema9, lookback)
        # Decay when EMA9 is falling (for a BUY trade)
        if   ema_slope <= -2.0: ema_d = 25
        elif ema_slope <= -1.0: ema_d = 20
        elif ema_slope <= -0.3: ema_d = 12
        elif ema_slope <=  0.0: ema_d =  6
        else:                    ema_d =  0

        # ── Slope 2: ADX (Gamma / trend energy) ───────────────────────────────
        try:
            from strategies import calculate_adx
            adx_s     = calculate_adx(df, 14)
            adx_slope = _slope(adx_s, lookback)
        except Exception:
            adx_slope = 0.0
        if   adx_slope <= -3.0: adx_d = 25
        elif adx_slope <= -1.5: adx_d = 18
        elif adx_slope <= -0.5: adx_d = 10
        elif adx_slope <=  0.0: adx_d =  4
        else:                    adx_d =  0

        # ── Slope 3: Volume (OI participation) ────────────────────────────────
        vol_slope = _slope(volume.rolling(3).mean(), lookback)
        if   vol_slope <= -20: vol_d = 25
        elif vol_slope <= -10: vol_d = 18
        elif vol_slope <=  -5: vol_d = 12
        elif vol_slope <=   0: vol_d =  5
        else:                   vol_d =  0

        # ── Slope 4: Price ROC slope ───────────────────────────────────────────
        roc   = close.pct_change(3) * 100
        roc_slope = _slope(roc.rolling(3).mean(), lookback)
        if   roc_slope <= -1.5: roc_d = 25
        elif roc_slope <= -0.7: roc_d = 18
        elif roc_slope <= -0.2: roc_d = 10
        elif roc_slope <=  0.0: roc_d =  5
        else:                    roc_d =  0

        decay = ema_d + adx_d + vol_d + roc_d

        if   decay >= 75: label = "Critical Decay";  ex = True
        elif decay >= 55: label = "High Decay";       ex = True
        elif decay >= 35: label = "Moderate Decay";   ex = False
        elif decay >= 15: label = "Low Decay";        ex = False
        else:              label = "Healthy";           ex = False

        comps = {
            "Delta (EMA9)": {"decay": ema_d, "slope": round(ema_slope,3)},
            "Gamma (ADX)":  {"decay": adx_d, "slope": round(adx_slope,3)},
            "Volume (OI)":  {"decay": vol_d, "slope": round(vol_slope,3)},
            "Price ROC":    {"decay": roc_d, "slope": round(roc_slope,3)},
        }

        return {
            "decay_score":  decay,
            "label":        label,
            "exit_signal":  ex,
            "components":   comps,
            "ema_slope":    round(ema_slope, 3),
            "adx_slope":    round(adx_slope, 3),
            "vol_slope":    round(vol_slope, 3),
            "summary": (
                f"{'🔴 EXIT SIGNAL' if ex else ('🟡 Watch' if decay >= 35 else '🟢 Healthy')} — "
                f"Decay {decay}/100 ({label}) | "
                f"EMA9↗{ema_slope:+.2f}% ADX↗{adx_slope:+.2f}% Vol↗{vol_slope:+.1f}%"
            ),
        }
    except Exception as e:
        return {**empty, "summary": f"Decay error: {e}"}


# ══════════════════════════════════════════════════════════════════════════════
# MODULE 13 — CONFIDENCE DRIFT ENGINE
# Tracks how trade confidence decays bar-by-bar after entry.
# ══════════════════════════════════════════════════════════════════════════════

def calculate_confidence_drift(df: pd.DataFrame, entry_bar_offset: int,
                                option_type: str = "CE") -> list:
    """
    Returns a list of confidence scores at each bar after entry.
    Used for the drift visualization chart.

    entry_bar_offset: how many bars ago the trade was entered
    Returns: [{"bar": 0, "confidence": 85, "label": "High"}, ...]
    """
    if df is None or len(df) < max(entry_bar_offset + 1, 30):
        return []

    drift = []
    start = max(len(df) - entry_bar_offset - 1, 30)

    for i in range(start, len(df)):
        window = df.iloc[max(0, i - 29): i + 1]
        if len(window) < 14:
            continue
        try:
            cf = calculate_trade_confidence(window, option_type=option_type)
            bar_num = i - start
            drift.append({
                "bar":        bar_num,
                "confidence": cf.get("confidence", 50),
                "tier":       cf.get("tier", "Unknown"),
            })
        except Exception:
            pass

    return drift


# ══════════════════════════════════════════════════════════════════════════════
# MODULE 14 — AI TRADE ANALYST
# Generates a plain-English commentary calling Claude claude-sonnet-4-6 via HTTP.
# Falls back to a rule-based commentary if the API call fails.
# ══════════════════════════════════════════════════════════════════════════════

import json as _json

def generate_ai_commentary(health_result: dict, trend_energy: dict,
                             momentum_decay: dict, narrative: dict,
                             entry_conditions: str = "",
                             api_key: str = "") -> str:
    """
    Calls Claude claude-sonnet-4-6 to produce a 3-4 sentence market commentary.
    Falls back to rule-based commentary if API key is missing or call fails.

    The prompt contains only numerical/categorical data — no chart images.
    """
    health_score  = health_result.get("health", 50)
    health_status = health_result.get("status", "Watch")
    energy        = trend_energy.get("energy", 50)
    energy_label  = trend_energy.get("label", "Unknown")
    decay         = momentum_decay.get("decay_score", 0)
    decay_label   = momentum_decay.get("label", "Healthy")
    rev_prob      = narrative.get("reversal_prob", 0)
    action        = narrative.get("suggested_action", "Hold")
    curr_status   = narrative.get("current_status", [])

    # Try Claude API if key provided
    if api_key and len(api_key) > 10:
        try:
            import urllib.request
            payload = {
                "model": "claude-sonnet-4-6",
                "max_tokens": 200,
                "messages": [{
                    "role": "user",
                    "content": (
                        f"You are a professional NSE options trader. Write 3 concise sentences "
                        f"of market commentary for this open trade:\n"
                        f"- Trade Health: {health_score}/100 ({health_status})\n"
                        f"- Trend Energy: {energy}/100 ({energy_label})\n"
                        f"- Momentum Decay: {decay}/100 ({decay_label})\n"
                        f"- Reversal Probability: {rev_prob}%\n"
                        f"- Current factors: {'; '.join(curr_status[:4])}\n"
                        f"- Entry conditions: {entry_conditions[:200]}\n"
                        f"Be direct. Focus on what the trader should watch or do."
                    )
                }]
            }
            req = urllib.request.Request(
                "https://api.anthropic.com/v1/messages",
                data=_json.dumps(payload).encode(),
                headers={
                    "Content-Type": "application/json",
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                },
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = _json.loads(resp.read())
                return data["content"][0]["text"].strip()
        except Exception:
            pass  # fall through to rule-based

    # ── Rule-based fallback ────────────────────────────────────────────────────
    lines = []
    if health_score >= 70:
        lines.append(f"Trade is in healthy territory with {health_score}/100 health score.")
    elif health_score >= 50:
        lines.append(f"Trade is weakening — health at {health_score}/100. Monitor closely.")
    else:
        lines.append(f"Trade is deteriorating — health only {health_score}/100. Consider exit.")

    if energy >= 60:
        lines.append(f"Market trend energy is {energy}/100 ({energy_label}) — conditions support continuation.")
    elif energy >= 40:
        lines.append(f"Trend energy weakening at {energy}/100 — market entering consolidation.")
    else:
        lines.append(f"Trend energy collapsed to {energy}/100 ({energy_label}) — sideways conditions.")

    if decay >= 55:
        lines.append(f"Momentum decay score {decay}/100 signals early deterioration in Delta/Volume/ADX.")
    elif rev_prob >= 50:
        lines.append(f"Reversal probability elevated at {rev_prob}%. {action}.")
    else:
        lines.append(f"Momentum intact. Suggested action: {action}.")

    return " ".join(lines)


# ══════════════════════════════════════════════════════════════════════════════
# TRADE PROTECTION ENGINE  (TPE)
# The missing layer between "analysis" and "automatic exit before stoploss".
#
# Core philosophy (from user requirement):
#   "I do not want to see any alert in LOSS status."
#
# Price-based survival logic:
#   Scenario A: price > entry AND health declining → EXIT NOW (lock in profit)
#   Scenario B: price ≈ entry ± 2% AND health recovering → MONITOR (give chance)
#   Scenario C: price > entry by > 8% AND any health → move SL above entry
#   Scenario D: price < entry AND health critical → exit early (reduce loss)
#   Scenario E: health strong at all prices → HOLD with trailing SL
# ══════════════════════════════════════════════════════════════════════════════

def evaluate_trade_survival(
    entry_price:    float,
    current_price:  float,
    health_score:   int   = 50,
    reversal_prob:  int   = 30,
    confidence:     int   = 50,
    trend_energy:   int   = 50,
    gamma_score:    int   = 50,
    atr:            float = 0.0,
    bars_held:      int   = 0,
    charges_per_unit: float = 0.0,   # AngelOne F&O charges per unit (from calculate_fo_charges)
) -> dict:
    """
    Weighted Trade Survival Score (0–100).

    Weights (must sum to 100):
      Trade Health       30%
      Reversal Prob inv  25%   (100 – reversal_probability)
      Confidence         20%
      Trend Energy       15%
      Gamma Support      10%

    Price Logic (the key innovation):
    ┌──────────────────────────────┬───────────────────────────────────────────┐
    │ Price Position               │ Action                                    │
    ├──────────────────────────────┼───────────────────────────────────────────┤
    │ > entry & survival < 45      │ EXIT_PROFIT — lock in gain before reversal│
    │ > entry & survival 45–65     │ TRAIL_SL    — move SL to break-even+      │
    │ ≈ entry (±2%) & survival<40  │ EXIT_EVEN   — exit near break-even        │
    │ ≈ entry (±2%) & survival≥55  │ MONITOR     — health recoverable           │
    │ > entry by ≥8%               │ TRAIL_SL    — always trail when 8%+ up    │
    │ < entry & survival < 32      │ EXIT_LOSS   — cut early, less damage       │
    │ survival ≥ 65                │ HOLD                                       │
    └──────────────────────────────┴───────────────────────────────────────────┘
    """
    # Clamp inputs
    health_score  = max(0, min(100, health_score))
    reversal_prob = max(0, min(100, reversal_prob))
    confidence    = max(0, min(100, confidence))
    trend_energy  = max(0, min(100, trend_energy))
    gamma_score   = max(0, min(100, gamma_score))

    # Weighted survival score
    survival = (
        health_score      * 0.30 +
        (100 - reversal_prob) * 0.25 +
        confidence        * 0.20 +
        trend_energy      * 0.15 +
        gamma_score       * 0.10
    )

    # Price position relative to entry
    pnl_pct  = (current_price - entry_price) / entry_price * 100 if entry_price > 0 else 0.0
    in_profit  = current_price > entry_price
    near_entry = abs(pnl_pct) <= 2.0      # within 2% of entry
    big_profit = pnl_pct >= 8.0           # meaningful profit — always trail here

    # ── Decision tree ─────────────────────────────────────────────────────────
    action   = "HOLD"
    reason   = ""
    urgency  = "LOW"

    if big_profit and survival >= 65:
        action  = "TRAIL_SL"
        reason  = (f"+{pnl_pct:.1f}% profit, health {survival:.0f}/100 — "
                   f"move SL above entry to protect gain")
        urgency = "LOW"

    elif big_profit and survival < 65:
        action  = "TRAIL_SL"
        reason  = (f"+{pnl_pct:.1f}% profit but health declining to {survival:.0f}/100 — "
                   f"tighten SL above entry immediately")
        urgency = "MEDIUM"

    elif in_profit and survival < 45:
        action  = "EXIT_PROFIT"
        reason  = (f"Price +{pnl_pct:.1f}% above entry (₹{current_price:.2f} vs ₹{entry_price:.2f}). "
                   f"Survival score {survival:.0f}/100 — story changing. "
                   f"EXIT NOW to lock in profit before reversal.")
        urgency = "HIGH"

    elif in_profit and survival < 65:
        action  = "TRAIL_SL"
        reason  = (f"+{pnl_pct:.1f}% profit, survival {survival:.0f}/100 weakening — "
                   f"move SL to break-even, watch closely")
        urgency = "MEDIUM"

    elif near_entry and survival < 40:
        action  = "EXIT_EVEN"
        reason  = (f"Price near entry (₹{current_price:.2f} vs ₹{entry_price:.2f}, {pnl_pct:+.1f}%). "
                   f"Survival {survival:.0f}/100 critical. EXIT at break-even — do not let it turn into loss.")
        urgency = "HIGH"

    elif near_entry and 40 <= survival < 55:
        action  = "MONITOR"
        reason  = (f"Price near entry ({pnl_pct:+.1f}%), survival {survival:.0f}/100. "
                   f"Health suggests recovery possible — monitor every candle.")
        urgency = "MEDIUM"

    elif near_entry and survival >= 55:
        action  = "HOLD"
        reason  = (f"Price near entry ({pnl_pct:+.1f}%), survival {survival:.0f}/100. "
                   f"Health supportive — stay in trade, recovery likely.")
        urgency = "LOW"

    elif not in_profit and not near_entry and survival < 45:
        # Raised from 32 → 45: survival 44 was triggering MONITOR with -22% loss
        # and health 33/100. Combined deterioration = exit, not monitor.
        action  = "EXIT_LOSS"
        reason  = (f"Price {pnl_pct:.1f}% below entry. Survival {survival:.0f}/100 — "
                   f"exit early to limit damage. Better than waiting for full SL hit.")
        urgency = "HIGH"

    elif not in_profit and not near_entry and survival < 58:
        action  = "MONITOR"
        reason  = (f"Price {pnl_pct:.1f}% below entry. Survival {survival:.0f}/100 — "
                   f"SL protection active, watch health closely.")
        urgency = "MEDIUM"

    else:
        action  = "HOLD"
        reason  = (f"Survival {survival:.0f}/100 — trade intact. "
                   f"Price {pnl_pct:+.1f}% vs entry. Continue.")
        urgency = "LOW"

    # ── Charges-aware break-even SL ──────────────────────────────────────────
    # CRITICAL: entry+0.1% LOOKS like break-even but is a NET LOSS after charges.
    # AngelOne F&O round-trip charges ≈ 0.5% of entry for ₹200 NIFTY option.
    # If charges_per_unit is passed, use it. Otherwise estimate ~0.55%.
    if charges_per_unit > 0:
        _charges_be  = entry_price + charges_per_unit          # true break-even price
        _charges_buf = entry_price + charges_per_unit * 1.5    # be + 50% buffer
    else:
        _charges_be  = entry_price * 1.0055   # ~₹201 for ₹200 option
        _charges_buf = entry_price * 1.008    # ~₹201.6

    new_sl = None
    if action in ("TRAIL_SL",) and entry_price > 0:
        if pnl_pct >= 16:
            new_sl = max(current_price * 0.995, _charges_buf)
        elif pnl_pct >= 8:
            new_sl = _charges_buf
        else:
            new_sl = _charges_be

    # Status label
    if   survival >= 80: status, icon = "Healthy",          "🟢"
    elif survival >= 65: status, icon = "Watch",             "🟡"
    elif survival >= 50: status, icon = "Weakening",         "🟠"
    elif survival >= 32: status, icon = "Critical",          "🔴"
    else:                 status, icon = "Protect Capital",  "⛔"

    return {
        "survival_score": round(survival, 1),
        "status":         status,
        "status_icon":    icon,
        "action":         action,
        "reason":         reason,
        "urgency":        urgency,
        "pnl_pct":        round(pnl_pct, 2),
        "in_profit":      in_profit,
        "near_entry":     near_entry,
        "big_profit":     big_profit,
        "new_sl":         round(new_sl, 2) if new_sl else None,
        "should_exit":    action in ("EXIT_PROFIT", "EXIT_EVEN", "EXIT_LOSS"),
        "should_trail":   action == "TRAIL_SL",
        "summary": f"{icon} Survival {survival:.0f}/100 ({status}) | {action} | {reason[:80]}",
    }


# ══════════════════════════════════════════════════════════════════════════════
# BIDIRECTIONAL VALIDATION ENGINE
# "Don't buy CE when PE is also being aggressively bought."
#
# For every CE entry, compute how actively PE is being bought simultaneously.
# If PE buyers are strong (high PE threat), the market is seeing BOTH bullish
# and bearish positioning — contradictory signals → reject the CE trade.
#
# Net Direction Score = CE Strength − PE Threat
#   ≥ 35 → CE dominates → trade allowed
#   15–35 → ambiguous → caution
#   < 15 → PE threat too strong → reject
# ══════════════════════════════════════════════════════════════════════════════

def calculate_bidirectional_score(
    primary_df:  pd.DataFrame,
    opposite_df: pd.DataFrame,
    trade_type:  str = "CE",
    lookback:    int = 30,
) -> dict:
    """
    Computes the Net Direction Score = Primary Strength − Opposite Threat.

    For a CE trade:
      primary_df  = CE option candle data
      opposite_df = PE option candle data
      trade_type  = "CE"

    For a PE trade:
      primary_df  = PE option candle data
      opposite_df = CE option candle data
      trade_type  = "PE"

    Returns
    -------
    {
      primary_strength : int   0–100  (how strongly the primary is being bought)
      opposite_threat  : int   0–100  (how strongly the opposite is being bought)
      net_score        : int          (primary - opposite; >= 35 = trade allowed)
      valid            : bool         (True if net_score >= 35)
      verdict          : str
      summary          : str
    }
    """
    empty = {
        "primary_strength": 50, "opposite_threat": 0,
        "net_score": 50, "valid": True,
        "verdict": "No opposite data — allowed by default",
        "summary": "Bidirectional check skipped (no opposite data)"
    }
    if primary_df is None  or len(primary_df) < 14:
        return empty
    if opposite_df is None or len(opposite_df) < 14:
        return empty

    # Use aligned lookback window
    p_df = primary_df.tail(lookback).copy()
    o_df = opposite_df.tail(lookback).copy()

    # ── Primary Strength: how strongly is the primary option being bought? ───
    # Use the same OI + Trend logic (both positive = option in uptrend with buyers)
    p_oi  = analyze_oi_activity(p_df)
    p_vwap_pct = 0.0
    try:
        p_tp   = (p_df["high"] + p_df["low"] + p_df["close"]) / 3
        p_vwap = float((p_tp * p_df["volume"]).cumsum().iloc[-1] /
                       p_df["volume"].cumsum().iloc[-1])
        p_vwap_pct = (float(p_df["close"].iloc[-1]) - p_vwap) / p_vwap * 100
    except Exception:
        pass

    p_oi_act = p_oi.get("activity", "")
    p_oi_pts = 30 if "Long Build-up" in p_oi_act else 15 if "Short Covering" in p_oi_act else 0
    p_vwap_pts = 20 if p_vwap_pct > 0 else 0

    # EMA momentum
    p_ema9  = float(p_df["close"].ewm(span=9, adjust=False).mean().iloc[-1])
    p_above = float(p_df["close"].iloc[-1]) > p_ema9
    p_ema_pts = 20 if p_above else 0

    # Volume participation
    p_vol_r = float(p_df["volume"].iloc[-1]) / (float(p_df["volume"].rolling(10).mean().iloc[-1]) or 1)
    p_vol_pts = 15 if p_vol_r >= 1.2 else 10 if p_vol_r >= 0.8 else 5

    # ADX
    try:
        from strategies import calculate_adx
        p_adx_s = calculate_adx(p_df, 14)
        p_adx   = float(p_adx_s.iloc[-1])
    except Exception:
        p_adx = 20
    p_adx_pts = 15 if p_adx >= 25 else 10 if p_adx >= 18 else 5

    primary_strength = min(100, p_oi_pts + p_vwap_pts + p_ema_pts + p_vol_pts + p_adx_pts)

    # ── Opposite Threat: how strongly is the opposite option being bought? ───
    # High opposite strength = conflicting pressure = threat to the primary trade
    o_oi  = analyze_oi_activity(o_df)
    o_vwap_pct = 0.0
    try:
        o_tp   = (o_df["high"] + o_df["low"] + o_df["close"]) / 3
        o_vwap = float((o_tp * o_df["volume"]).cumsum().iloc[-1] /
                       o_df["volume"].cumsum().iloc[-1])
        o_vwap_pct = (float(o_df["close"].iloc[-1]) - o_vwap) / o_vwap * 100
    except Exception:
        pass

    o_oi_act = o_oi.get("activity", "")
    o_oi_pts = 30 if "Long Build-up" in o_oi_act else 15 if "Short Covering" in o_oi_act else 0
    o_vwap_pts = 20 if o_vwap_pct > 0 else 0

    o_ema9  = float(o_df["close"].ewm(span=9, adjust=False).mean().iloc[-1])
    o_above = float(o_df["close"].iloc[-1]) > o_ema9
    o_ema_pts = 20 if o_above else 0

    o_vol_r = float(o_df["volume"].iloc[-1]) / (float(o_df["volume"].rolling(10).mean().iloc[-1]) or 1)
    o_vol_pts = 15 if o_vol_r >= 1.2 else 10 if o_vol_r >= 0.8 else 5

    try:
        o_adx_s = calculate_adx(o_df, 14)
        o_adx   = float(o_adx_s.iloc[-1])
    except Exception:
        o_adx = 20
    o_adx_pts = 15 if o_adx >= 25 else 10 if o_adx >= 18 else 5

    opposite_threat = min(100, o_oi_pts + o_vwap_pts + o_ema_pts + o_vol_pts + o_adx_pts)

    # ── Net Direction Score ───────────────────────────────────────────────────
    net_score = primary_strength - opposite_threat

    if   net_score >= 40: verdict = "✅ Strong conviction — trade allowed"
    elif net_score >= 20: verdict = "⚠ Moderate conviction — caution"
    elif net_score >=  0: verdict = "🟠 Low conviction — avoid"
    else:                  verdict = "🔴 Opposite dominating — BLOCK"

    valid = net_score >= 20   # require at least 20-point dominance

    opp_type = "PE" if trade_type.upper() == "CE" else "CE"
    return {
        "primary_strength": primary_strength,
        "opposite_threat":  opposite_threat,
        "net_score":        net_score,
        "valid":            valid,
        "verdict":          verdict,
        "primary_type":     trade_type,
        "opposite_type":    opp_type,
        "summary": (
            f"{trade_type} Strength={primary_strength} | "
            f"{opp_type} Threat={opposite_threat} | "
            f"Net={net_score:+} | {verdict}"
        ),
    }


# ══════════════════════════════════════════════════════════════════════════════
# TRADE ADMISSION CONTROL ENGINE  (TACE)
# "The engine already knows which trades are weak. The execution layer must
#  respect that knowledge." — reviewer
#
# Every potential trade must pass ALL gates before entry is allowed.
# Gates are ordered from cheapest to compute to most expensive.
# ══════════════════════════════════════════════════════════════════════════════

def run_tace(df: pd.DataFrame, option_type: str = "CE",
              opposite_df: "pd.DataFrame | None" = None) -> dict:
    """
    Run ALL Trade Admission Control gates on a potential entry.

    Required (as per reviewer recommendation):
      BullScore   >= 70   (trend_strength engine)
      Confidence  >= 70   (trade_confidence engine — Module 6)
      TrendEnergy >= 40   (sideways killer — Module 11)
      DirectionalConviction: Trend + OI cannot BOTH be 0 (no thesis at all)

    Optional (if opposite DF available):
      Bidirectional Net >= 20 (primary strength - opposite threat)

    Returns
    -------
    {
      "approved": bool,
      "reason":   str,
      "gates":    {gate_name: {"value":..., "required":..., "pass":bool}},
      "bull_score": int,
      "confidence": int,
      "energy":     int,
    }
    """
    empty = {"approved": True, "reason": "TACE skipped (insufficient data)", "gates": {}}
    if df is None or len(df) < 20:
        return empty

    gates = {}

    try:
        # ── Gate 1: BullScore ≥ 70 ──────────────────────────────────────────
        ts   = calculate_trend_strength(df)
        bull = ts.get("bull_score", 0)
        gates["BullScore"] = {"value": bull, "required": 70, "pass": bull >= 70,
                               "label": f"{bull}/100"}

        # ── Gate 2: Confidence ≥ 70 ─────────────────────────────────────────
        cf   = calculate_trade_confidence(df, option_type=option_type)
        conf = cf.get("confidence", 0)
        tier = cf.get("tier", "Unknown")
        gates["Confidence"] = {"value": conf, "required": 70, "pass": conf >= 70,
                                "label": f"{conf}/100 [{tier}]"}

        # ── Gate 3: Trend Energy ≥ 40 (not sideways) ────────────────────────
        te     = calculate_trend_energy(df)
        energy = te.get("energy", 0)
        gates["TrendEnergy"] = {"value": energy, "required": 40, "pass": energy >= 40,
                                 "label": f"{energy}/100 ({te.get('label','?')})"}

        # ── Gate 4: Directional Conviction ──────────────────────────────────
        facts   = cf.get("factors", {})
        t_pts   = facts.get("Trend", {}).get("points", 10)
        o_pts   = facts.get("OI",    {}).get("points", 10)
        both_zero = (t_pts == 0 and o_pts == 0)
        gates["DirectionalConviction"] = {
            "value": t_pts + o_pts, "required": 1,
            "pass": not both_zero,
            "label": f"Trend={t_pts} OI={o_pts}" + (" ← BOTH ZERO" if both_zero else "")
        }

        # ── Gate 5: Net Edge ≥ 20 (CE Strength − PE Threat) ────────────────
        # Uses calculate_net_edge for consistency with _check_entry_signals.
        if opposite_df is not None and len(opposite_df) >= 20:
            try:
                ne = calculate_net_edge(df, opposite_df, option_type)
                ne_val = ne.get("net_edge", 50)
                gates["NetEdge"] = {
                    "value": round(ne_val, 1), "required": 20,
                    "pass": ne_val >= 20,
                    "label": (f"{option_type} Strength {ne['ce_strength']} − "
                              f"Opp Threat {ne['pe_threat']} = Net {ne_val:+.0f}"),
                    "ce_strength":     ne.get("ce_strength", 50),
                    "opposite_threat": ne.get("pe_threat",   50),
                }
            except Exception:
                pass   # fail-open if net_edge calc fails

    except Exception as e:
        return {**empty, "reason": f"TACE error: {e}"}

    failed   = {k: v for k, v in gates.items() if not v["pass"]}
    approved = len(failed) == 0

    bull = gates.get("BullScore",    {}).get("value", 0)
    conf = gates.get("Confidence",   {}).get("value", 0)
    en   = gates.get("TrendEnergy",  {}).get("value", 0)

    reason = (
        "✅ TACE APPROVED — all gates passed"
        if approved else
        "❌ TACE REJECTED — " + " | ".join(
            f"{k}: {v['label']}" for k, v in failed.items()
        )
    )

    return {
        "approved":   approved,
        "reason":     reason,
        "gates":      gates,
        "failed":     failed,
        "bull_score": bull,
        "confidence": conf,
        "energy":     en,
        "n_failed":   len(failed),
    }


# ══════════════════════════════════════════════════════════════════════════════
# BIDIRECTIONAL VALIDATION ENGINE
# "The single biggest weakness: CE signal evaluated without PE context."
# ══════════════════════════════════════════════════════════════════════════════

def calculate_bidirectional_score(primary_df: pd.DataFrame,
                                   opposite_df: pd.DataFrame,
                                   trade_type:  str = "CE") -> dict:
    """
    Measures the NET direction score by weighing primary option strength
    against the opposite option's threat (building counter-position).

    CE Trade:
      CE Strength  = CE confidence score (buyers entering CE)
      PE Threat    = PE confidence score (how aggressively PE is being bought)
      Net          = CE_Strength  − PE_Threat × 0.5
      → Net ≥ 20: trade allowed, PE pressure not dominant
      → Net < 20:  PE pressure overwhelming CE signal — REJECT

    Returns
    -------
    {
      "net_score":       float,   # CE_strength - PE_threat*0.5
      "primary_score":   int,
      "opposite_threat": int,
      "trade_allowed":   bool,
      "summary":         str,
    }
    """
    empty = {"net_score": 50.0, "primary_score": 50, "opposite_threat": 50,
             "trade_allowed": True, "summary": "Bidirectional: insufficient data"}
    if primary_df is None or opposite_df is None:
        return empty
    if len(primary_df) < 14 or len(opposite_df) < 14:
        return empty

    try:
        opp_type = "PE" if trade_type.upper() == "CE" else "CE"

        primary_cf = calculate_trade_confidence(primary_df, option_type=trade_type)
        primary_s  = primary_cf.get("confidence", 50)

        opp_cf    = calculate_trade_confidence(opposite_df, option_type=opp_type)
        opp_s     = opp_cf.get("confidence", 50)

        # Threat is half-weighted: opposite building doesn't kill trade unless very strong
        net = primary_s - (opp_s * 0.5)

        return {
            "net_score":       round(net, 1),
            "primary_score":   primary_s,
            "opposite_threat": opp_s,
            "trade_allowed":   net >= 20,
            "summary": (
                f"{'✅' if net>=20 else '❌'} "
                f"{trade_type} Strength {primary_s}/100 | "
                f"{opp_type} Threat {opp_s}/100 | "
                f"Net {net:.0f} ({'PASS' if net>=20 else 'FAIL'})"
            ),
        }
    except Exception as e:
        return {**empty, "summary": f"Bidirectional error: {e}"}


# ══════════════════════════════════════════════════════════════════════════════
# BROKER CHARGES HELPER (re-export from trade_guardian for convenience)
# Importable as: from market_intelligence import calculate_fo_charges
# ══════════════════════════════════════════════════════════════════════════════

def calculate_fo_charges(entry_price: float, exit_price: float,
                          lots: int = 1, lot_size: int = 75) -> dict:
    """
    AngelOne F&O charges (verified schedule 2025-2026).
    See trade_guardian.calculate_fo_charges for detailed breakdown.
    """
    try:
        from trade_guardian import calculate_fo_charges as _cfc
        return _cfc(entry_price, exit_price, lots, lot_size)
    except ImportError:
        # Inline fallback if trade_guardian not importable
        buy_val   = float(entry_price) * lot_size * lots
        sell_val  = float(exit_price)  * lot_size * lots
        turnover  = buy_val + sell_val
        brokerage = 40.0
        stt       = 0.000625  * sell_val
        exchange  = 0.00053   * turnover
        sebi      = 0.000001  * turnover
        gst       = 0.18 * (brokerage + exchange + sebi)
        stamp     = 0.00003   * buy_val
        total     = brokerage + stt + exchange + sebi + gst + stamp
        per_unit  = total / (lots * lot_size)
        return {
            "total": round(total, 2),
            "per_unit": round(per_unit, 4),
            "breakeven_price": round(float(entry_price) + per_unit, 2),
            "breakeven_pct":   round(per_unit / float(entry_price) * 100, 4),
        }


# ══════════════════════════════════════════════════════════════════════════════
# NET EDGE ENGINE
# The reviewer's key metric: CE Strength − PE Threat.
# If Net Edge < 20, the trade has insufficient directional advantage.
#
# "CE Strength 88 - PE Threat 76 = Net Edge 12 → REJECTED"
# ══════════════════════════════════════════════════════════════════════════════

def calculate_net_edge(primary_df: pd.DataFrame,
                        opposite_df: pd.DataFrame,
                        trade_type: str = "CE") -> dict:
    """
    Net Edge = CE_Strength − PE_Threat

    This is a stronger signal than PE_Threat alone because it compares
    both sides simultaneously, not just looking at one side.

    Thresholds
    ──────────
    Net Edge >= 30   Strong advantage → Trade
    Net Edge >= 20   Sufficient edge  → Trade
    Net Edge  < 20   Insufficient edge → REJECT
    Net Edge  <  0   Bears stronger  → REJECT (opposite side dominating)
    """
    empty = {"net_edge": 50, "ce_strength": 50, "pe_threat": 50,
             "trade_allowed": True, "summary": "Net Edge: insufficient data"}
    if primary_df is None or opposite_df is None:
        return empty
    if len(primary_df) < 14 or len(opposite_df) < 14:
        return empty

    try:
        opp_type = "PE" if trade_type.upper() == "CE" else "CE"

        ce_cf = calculate_trade_confidence(primary_df,  option_type=trade_type)
        pe_cf = calculate_trade_confidence(opposite_df, option_type=opp_type)

        ce_strength = ce_cf.get("confidence", 50)
        pe_threat   = pe_cf.get("confidence", 50)
        net_edge    = ce_strength - pe_threat

        # Additional: Bull/Bear army from trend strength
        ce_ts = calculate_trend_strength(primary_df)
        pe_ts = calculate_trend_strength(opposite_df)
        bull_army = int(ce_ts.get("bull_score", 50) * 0.7 + ce_strength * 0.3)
        bear_army = int(pe_ts.get("bull_score", 50) * 0.7 + pe_threat   * 0.3)

        allowed = net_edge >= 20

        if   net_edge >= 30: verdict, icon = "Strong edge",       "🟢"
        elif net_edge >= 20: verdict, icon = "Sufficient edge",   "🟡"
        elif net_edge >= 0:  verdict, icon = "Insufficient edge", "🟠"
        else:                verdict, icon = "Bears stronger",    "🔴"

        return {
            "net_edge":    round(net_edge, 1),
            "ce_strength": ce_strength,
            "pe_threat":   pe_threat,
            "bull_army":   bull_army,
            "bear_army":   bear_army,
            "advantage":   bull_army - bear_army,
            "trade_allowed": allowed,
            "verdict":     verdict,
            "summary": (
                f"{icon} {trade_type} Strength {ce_strength}/100 − "
                f"{opp_type} Threat {pe_threat}/100 = "
                f"Net Edge {net_edge:+.0f} ({verdict})"
            ),
        }
    except Exception as e:
        return {**empty, "summary": f"Net Edge error: {e}"}
