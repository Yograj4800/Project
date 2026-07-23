"""
strategies.py - Advanced Trading Strategies for NIFTY 50
Includes: 4 original strategies + 6 new strategies = 10 total strategies
"""

import pandas as pd
import numpy as np
import time
from datetime import datetime
from backtesting_metrics import Trade, BacktestMetrics


_STRATEGY_HEARTBEAT: dict[str, dict] = {}
_STRATEGY_FREEZE_GAP_SEC = 90.0
_STRATEGY_STUCK_SEC = 90.0
_STRATEGY_SLOW_MS = 25.0


def get_strategy_heartbeat_snapshot() -> dict:
    """Read-only shallow snapshot of per-strategy heartbeat timestamps."""
    return {k: dict(v) for k, v in _STRATEGY_HEARTBEAT.items()}

def calculate_atr(df, period=14):
    data = df.copy()
    high_low = data['high'] - data['low']
    high_close = np.abs(data['high'] - data['close'].shift(1))
    low_close = np.abs(data['low'] - data['close'].shift(1))
    ranges = pd.concat([high_low, high_close, low_close], axis=1)
    true_range = ranges.max(axis=1) 
    return true_range.rolling(window=period).mean()

def calculate_adx(df, period=14):
    plus_dm = df['high'].diff()
    minus_dm = df['low'].shift(1) - df['low']
    pdm = pd.Series(np.where((plus_dm > minus_dm) & (plus_dm > 0), plus_dm, 0.0), index=df.index)
    mdm = pd.Series(np.where((minus_dm > plus_dm) & (minus_dm > 0), minus_dm, 0.0), index=df.index)
    tr = calculate_atr(df, period)
    plus_di = 100 * (pdm.ewm(alpha=1/period, adjust=False).mean() / tr)
    minus_di = 100 * (mdm.ewm(alpha=1/period, adjust=False).mean() / tr)
    dx = 100 * np.abs(plus_di - minus_di) / (plus_di + minus_di + 1e-10)
    adx = dx.ewm(alpha=1/period, adjust=False).mean()
    return adx.fillna(0)

# ============================================================================
# ORIGINAL 4 STRATEGIES
# ============================================================================

def apply_ema_crossover(df, fast_window=9, slow_window=21, atr_period=14, rr_ratio=2.0):
    """EMA Crossover Strategy - Golden Cross (BUY) / Death Cross (SELL)"""
    if df.empty or len(df) < slow_window: 
        return "NO_DATA", "WAIT", 0, 0, 0
    
    data = df.copy()
    data['EMA_Fast'] = data['close'].ewm(span=fast_window, adjust=False).mean()
    data['EMA_Slow'] = data['close'].ewm(span=slow_window, adjust=False).mean()
    data['ATR'] = calculate_atr(data, atr_period)
    
    curr_fast, curr_slow = data['EMA_Fast'].iloc[-1], data['EMA_Slow'].iloc[-1]
    prev_fast, prev_slow = data['EMA_Fast'].iloc[-2], data['EMA_Slow'].iloc[-2]
    latest_close = data['close'].iloc[-1]
    
    if prev_fast <= prev_slow and curr_fast > curr_slow: 
        return "🟢 EMA Crossover BUY", "BUY", latest_close, 0, 0
    elif prev_fast >= prev_slow and curr_fast < curr_slow: 
        return "🔴 EMA Crossover SELL", "SELL", latest_close, 0, 0
    
    return "🟡 WAITING", "WAIT", latest_close, 0, 0

def apply_fo_sniper(df, rr_ratio=3.0):
    """F&O Sniper - Volume Breakout Strategy"""
    if df.empty or len(df) < 10: 
        return "NO_DATA", "WAIT", 0, 0, 0
    
    data = df.copy()
    data['EMA_9'] = data['close'].ewm(span=9, adjust=False).mean()
    data['Vol_SMA'] = data['volume'].rolling(window=10).mean().shift(1)
    
    curr_close, prev_close = data['close'].iloc[-1], data['close'].iloc[-2]
    curr_ema, prev_ema = data['EMA_9'].iloc[-1], data['EMA_9'].iloc[-2]
    curr_vol, avg_vol = data['volume'].iloc[-1], data['Vol_SMA'].iloc[-1]
    
    if prev_close <= prev_ema and curr_close > curr_ema and curr_vol >= (avg_vol * 1.5): 
        return "🚀 SNIPER BUY (Vol Burst!)", "BUY", curr_close, 0, 0
    elif prev_close >= prev_ema and curr_close < curr_ema and curr_vol >= (avg_vol * 1.5): 
        return "🩸 SNIPER SELL (Vol Burst!)", "SELL", curr_close, 0, 0
    
    return "🟡 WAITING", "WAIT", curr_close, 0, 0

def apply_volatility_squeeze(df, rr_ratio=5.0):
    """Volatility Squeeze - Bollinger Band + Keltner Channel"""
    if df.empty or len(df) < 20: 
        return "NO_DATA", "WAIT", 0, 0, 0
    
    data = df.copy()
    data['ATR'] = calculate_atr(data, 20)
    data['SMA20'] = data['close'].rolling(20).mean()
    bb_upper = data['SMA20'] + (2 * data['close'].rolling(20).std())
    kc_upper = data['SMA20'] + (1.5 * data['ATR'])
    data['Squeeze'] = bb_upper < kc_upper
    
    curr_close = data['close'].iloc[-1]
    if data['Squeeze'].iloc[-2] and not data['Squeeze'].iloc[-1]: 
        if curr_close > data['SMA20'].iloc[-1]: 
            return "🌋 SQUEEZE BUY (Blast!)", "BUY", curr_close, 0, 0
        else: 
            return "🌋 SQUEEZE SELL (Blast!)", "SELL", curr_close, 0, 0
    
    return "🤫 SQUEEZING", "WAIT", curr_close, 0, 0

def apply_momentum_rider(df, rr_ratio=4.0):
    """Momentum Rider - MACD Crossover Strategy"""
    if df.empty or len(df) < 30: 
        return "NO_DATA", "WAIT", 0, 0, 0
    
    data = df.copy()
    data['MACD'] = data['close'].ewm(span=12).mean() - data['close'].ewm(span=26).mean()
    data['Signal'] = data['MACD'].ewm(span=9).mean()
    
    curr_close = data['close'].iloc[-1]
    curr_macd, prev_macd = data['MACD'].iloc[-1], data['MACD'].iloc[-2]
    curr_sig, prev_sig = data['Signal'].iloc[-1], data['Signal'].iloc[-2]
    
    if prev_macd <= prev_sig and curr_macd > curr_sig: 
        return "🔥 TREND BUY", "BUY", curr_close, 0, 0
    elif prev_macd >= prev_sig and curr_macd < curr_sig: 
        return "💥 TREND SELL", "SELL", curr_close, 0, 0
    
    return "🟡 WAITING", "WAIT", curr_close, 0, 0

# ============================================================================
# NEW STRATEGY 1: PATTERN RECOGNITION
# ============================================================================

def apply_pattern_recognition(df, min_wick_ratio=0.75, min_body_ratio=0.25):
    """Pattern Recognition - Pin Bars, Engulfing, Morning/Evening Stars"""
    if df.empty or len(df) < 3:
        return "NO_DATA", "WAIT", 0, 0, 0
    
    data = df.copy()
    data['body'] = abs(data['close'] - data['open'])
    data['total_range'] = data['high'] - data['low']
    data['upper_wick'] = data['high'] - data[['open', 'close']].max(axis=1)
    data['lower_wick'] = data[['open', 'close']].min(axis=1) - data['low']
    
    curr = data.iloc[-1]
    prev = data.iloc[-2]
    
    # Pin Bar Detection
    if curr['total_range'] > 0:
        if (curr['lower_wick'] / curr['total_range'] >= min_wick_ratio and 
            curr['body'] / curr['total_range'] <= min_body_ratio and
            curr['close'] > curr['open']):
            return f"📍 BULLISH PIN BAR", "BUY", curr['close'], 0, 0
        
        if (curr['upper_wick'] / curr['total_range'] >= min_wick_ratio and 
            curr['body'] / curr['total_range'] <= min_body_ratio and
            curr['close'] < curr['open']):
            return f"📍 BEARISH PIN BAR", "SELL", curr['close'], 0, 0
    
    # Engulfing Detection
    if (curr['close'] > prev['open'] and 
        curr['open'] < prev['close'] and
        curr['open'] < prev['low']):
        return "⬆️ BULLISH ENGULFING", "BUY", curr['close'], 0, 0
    
    if (curr['close'] < prev['open'] and 
        curr['open'] > prev['close'] and
        curr['open'] > prev['high']):
        return "⬇️ BEARISH ENGULFING", "SELL", curr['close'], 0, 0
    
    return "🟡 NO PATTERN", "WAIT", curr['close'], 0, 0

# ============================================================================
# NEW STRATEGY 2: SUPPORT/RESISTANCE BOUNCE
# ============================================================================

def apply_support_resistance(df, lookback=50, rejection_pct=0.20):
    """Support/Resistance Bounce Trading"""
    if df.empty or len(df) < lookback:
        return "NO_DATA", "WAIT", 0, 0, 0
    
    data = df.copy()
    curr_close = data['close'].iloc[-1]
    lookback_data = data.tail(lookback)
    
    # Find swing highs (resistance)
    resistance_levels = []
    for i in range(1, len(lookback_data) - 1):
        if (lookback_data.iloc[i]['high'] > lookback_data.iloc[i-1]['high'] and 
            lookback_data.iloc[i]['high'] > lookback_data.iloc[i+1]['high']):
            resistance_levels.append({
                'price': lookback_data.iloc[i]['high'],
                'distance': abs(lookback_data.iloc[i]['high'] - curr_close)
            })
    
    # Find swing lows (support)
    support_levels = []
    for i in range(1, len(lookback_data) - 1):
        if (lookback_data.iloc[i]['low'] < lookback_data.iloc[i-1]['low'] and 
            lookback_data.iloc[i]['low'] < lookback_data.iloc[i+1]['low']):
            support_levels.append({
                'price': lookback_data.iloc[i]['low'],
                'distance': abs(lookback_data.iloc[i]['low'] - curr_close)
            })
    
    if not resistance_levels and not support_levels:
        return "🟡 MONITORING LEVELS", "WAIT", curr_close, 0, 0

    closest_resistance = min(resistance_levels, key=lambda x: x['distance']) if resistance_levels else None
    closest_support = min(support_levels, key=lambda x: x['distance']) if support_levels else None

    atr_val = calculate_atr(data, 14).iloc[-1] if not data.empty else 0.0
    # Require a tighter proximity to level (25% ATR) and a confirming candle
    if closest_resistance:
        proximity = abs(data['high'].iloc[-1] - closest_resistance['price'])
        if proximity <= (atr_val * 0.25):
            # Confirm rejection: current close below open and moved away by at least 0.1 ATR
            if data['close'].iloc[-1] < data['open'].iloc[-1] and (closest_resistance['price'] - data['close'].iloc[-1]) >= (0.1 * atr_val):
                return f"🎯 RESISTANCE_BOUNCE", "SELL", curr_close, 0, 0

    if closest_support:
        proximity = abs(data['low'].iloc[-1] - closest_support['price'])
        if proximity <= (atr_val * 0.25):
            # Confirm bounce: current close above open and moved up by at least 0.1 ATR
            if data['close'].iloc[-1] > data['open'].iloc[-1] and (data['close'].iloc[-1] - closest_support['price']) >= (0.1 * atr_val):
                return f"🎯 SUPPORT_BOUNCE", "BUY", curr_close, 0, 0

    return "🟡 MONITORING LEVELS", "WAIT", curr_close, 0, 0

# ============================================================================
# NEW STRATEGY 3: VOLUME PROFILE
# ============================================================================

def apply_volume_profile(df, profile_length=100, volume_threshold=1.5):
    """Volume Profile Breakout Strategy"""
    if df.empty or len(df) < profile_length:
        return "NO_DATA", "WAIT", 0, 0, 0
    
    data = df.copy()
    recent_data = data.tail(profile_length)
    
    # Create price buckets
    price_min = recent_data['low'].min()
    price_max = recent_data['high'].max()
    num_buckets = 50
    bucket_size = (price_max - price_min) / num_buckets if num_buckets > 0 else 1
    
    buckets = {}
    for idx, row in recent_data.iterrows():
        bucket = int((row['close'] - price_min) / bucket_size) if bucket_size > 0 else 0
        bucket_price = price_min + (bucket * bucket_size)
        buckets[bucket_price] = buckets.get(bucket_price, 0) + row['volume']
    
    if not buckets:
        return "🟡 VOLUME MONITORING", "WAIT", data['close'].iloc[-1], 0, 0
    
    # Point of Control (POC)
    poc_price = max(buckets, key=buckets.get)
    
    curr_close = data['close'].iloc[-1]
    curr_vol = data['volume'].iloc[-1]
    avg_vol = data['volume'].tail(20).mean()
    vol_ratio = curr_vol / avg_vol if avg_vol > 0 else 0
    
    # Breakout ABOVE POC with volume
    if (curr_close > poc_price and 
        vol_ratio >= volume_threshold and 
        data['close'].iloc[-2] <= poc_price):
        return f"📊 VP BREAKOUT UP", "BUY", curr_close, 0, 0
    
    # Breakout BELOW POC with volume
    if (curr_close < poc_price and 
        vol_ratio >= volume_threshold and 
        data['close'].iloc[-2] >= poc_price):
        return f"📊 VP BREAKOUT DN", "SELL", curr_close, 0, 0
    
    return "🟡 VOLUME MONITORING", "WAIT", curr_close, 0, 0

# ============================================================================
# NEW STRATEGY 4: ICHIMOKU CLOUD
# ============================================================================

def apply_ichimoku(df, tenkan_period=9, kijun_period=26, senkou_span_b=52):
    """Ichimoku Cloud Trading System"""
    if df.empty or len(df) < senkou_span_b:
        return "NO_DATA", "WAIT", 0, 0, 0
    
    data = df.copy()
    
    # Tenkan-sen (Conversion Line)
    data['tenkan_high'] = data['high'].rolling(tenkan_period).max()
    data['tenkan_low'] = data['low'].rolling(tenkan_period).min()
    data['tenkan_sen'] = (data['tenkan_high'] + data['tenkan_low']) / 2
    
    # Kijun-sen (Base Line)
    data['kijun_high'] = data['high'].rolling(kijun_period).max()
    data['kijun_low'] = data['low'].rolling(kijun_period).min()
    data['kijun_sen'] = (data['kijun_high'] + data['kijun_low']) / 2
    
    # Senkou Span A
    data['senkou_span_a'] = ((data['tenkan_sen'] + data['kijun_sen']) / 2).shift(26)
    
    # Senkou Span B
    data['senkou_b_high'] = data['high'].rolling(senkou_span_b).max()
    data['senkou_b_low'] = data['low'].rolling(senkou_span_b).min()
    data['senkou_span_b'] = ((data['senkou_b_high'] + data['senkou_b_low']) / 2).shift(26)
    
    curr = data.iloc[-1]
    prev = data.iloc[-2]
    
    # Cloud determination
    cloud_top = max(curr['senkou_span_a'], curr['senkou_span_b']) if not (pd.isna(curr['senkou_span_a']) or pd.isna(curr['senkou_span_b'])) else curr['close']
    cloud_bottom = min(curr['senkou_span_a'], curr['senkou_span_b']) if not (pd.isna(curr['senkou_span_a']) or pd.isna(curr['senkou_span_b'])) else curr['close']
    
    curr_close = curr['close']
    
    # Bullish signal
    if (curr_close > cloud_top and 
        curr['tenkan_sen'] > curr['kijun_sen'] and
        prev['tenkan_sen'] <= prev['kijun_sen']):
        return f"☁️ ICHIMOKU BULLISH", "BUY", curr_close, 0, 0
    
    # Bearish signal
    if (curr_close < cloud_bottom and 
        curr['tenkan_sen'] < curr['kijun_sen'] and
        prev['tenkan_sen'] >= prev['kijun_sen']):
        return f"☁️ ICHIMOKU BEARISH", "SELL", curr_close, 0, 0
    
    return "🟡 ICHIMOKU MONITORING", "WAIT", curr_close, 0, 0

# ============================================================================
# NEW STRATEGY 5: RSI DIVERGENCE
# ============================================================================

def apply_rsi_divergence(df, rsi_period=14, lookback_bars=50):
    """RSI Divergence Detection"""
    if df.empty or len(df) < max(rsi_period, lookback_bars):
        return "NO_DATA", "WAIT", 0, 0, 0
    
    data = df.copy()
    
    # Calculate RSI
    delta = data['close'].diff()
    gain = (delta.where(delta > 0, 0)).rolling(window=rsi_period).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=rsi_period).mean()
    rs = gain / (loss + 1e-10)
    data['RSI'] = 100 - (100 / (1 + rs))
    
    curr_close = data['close'].iloc[-1]
    curr_rsi = data['RSI'].iloc[-1]
    
    # Check for RSI oversold/overbought
    if curr_rsi < 30 and curr_rsi > data['RSI'].iloc[-2]:
        return f"📈 RSI OVERSOLD BOUNCE", "BUY", curr_close, 0, 0
    
    if curr_rsi > 70 and curr_rsi < data['RSI'].iloc[-2]:
        return f"📉 RSI OVERBOUGHT REJECTION", "SELL", curr_close, 0, 0
    
    return "🟡 RSI MONITORING", "WAIT", curr_close, 0, 0

# ============================================================================
# NEW STRATEGY 6: BOLLINGER BANDS MEAN REVERSION
# ============================================================================

def apply_bollinger_mean_reversion(df, bb_period=20, bb_std_dev=2.0):
    """Bollinger Bands Mean Reversion Strategy"""
    if df.empty or len(df) < bb_period:
        return "NO_DATA", "WAIT", 0, 0, 0
    
    data = df.copy()
    
    # Calculate Bollinger Bands
    data['SMA_Middle'] = data['close'].rolling(bb_period).mean()
    data['BB_Std'] = data['close'].rolling(bb_period).std()
    data['BB_Upper'] = data['SMA_Middle'] + (bb_std_dev * data['BB_Std'])
    data['BB_Lower'] = data['SMA_Middle'] - (bb_std_dev * data['BB_Std'])
    
    curr = data.iloc[-1]
    prev = data.iloc[-2]
    
    curr_close = curr['close']
    middle = curr['SMA_Middle']
    upper = curr['BB_Upper']
    lower = curr['BB_Lower']
    
    # Long at lower band
    if (curr['low'] <= lower and 
        curr_close > (lower + (calculate_atr(data, 14).iloc[-1] * 0.2)) and
        prev['close'] > lower):
        return f"🎪 BB LONG (Touch LB)", "BUY", curr_close, 0, 0
    
    # Short at upper band
    if (curr['high'] >= upper and 
        curr_close < (upper - (calculate_atr(data, 14).iloc[-1] * 0.2)) and
        prev['close'] < upper):
        return f"🎪 BB SHORT (Touch UB)", "SELL", curr_close, 0, 0
    
    return "🟡 MONITORING BB", "WAIT", curr_close, 0, 0

# Master Matrix Logic
def master_algo_brain(df):
    if df.empty or len(df) < 30:
        return {"signal": "NO DATA", "action": "WAIT", "spot": 0, "matrix": {}}
    curr_close = df['close'].iloc[-1]
    sq_sig, sq_act, _, _, _ = apply_volatility_squeeze(df)
    sn_sig, sn_act, _, _, _ = apply_fo_sniper(df)
    mr_sig, mr_act, _, _, _ = apply_momentum_rider(df)
    em_sig, em_act, _, _, _ = apply_ema_crossover(df)
    matrix = {
        "Vol_Squeeze": {"signal": sq_sig, "action": sq_act},
        "FO_Sniper": {"signal": sn_sig, "action": sn_act},
        "Momentum_Rider": {"signal": mr_sig, "action": mr_act},
        "EMA_Trend": {"signal": em_sig, "action": em_act},
    }
    if sq_act in ["BUY", "SELL"]:
        return {"strategy": "Vol_Squeeze", "signal": sq_sig, "action": sq_act, "spot": curr_close, "matrix": matrix}
    if sn_act in ["BUY", "SELL"]:
        return {"strategy": "FO_Sniper", "signal": sn_sig, "action": sn_act, "spot": curr_close, "matrix": matrix}
    if mr_act in ["BUY", "SELL"]:
        return {"strategy": "Momentum_Rider", "signal": mr_sig, "action": mr_act, "spot": curr_close, "matrix": matrix}
    if em_act in ["BUY", "SELL"]:
        return {"strategy": "EMA_Trend", "signal": em_sig, "action": em_act, "spot": curr_close, "matrix": matrix}
    return {"strategy": "Hunting", "signal": "Monitoring all strategies concurrently.", "action": "WAIT", "spot": curr_close, "matrix": matrix}


def _normalize_action(action: str) -> str:
    a = str(action or "WAIT").upper()
    return a if a in ("BUY", "SELL", "WAIT") else "WAIT"


def _required_rows_for_strategy(name: str) -> int:
    return {
        "Vol_Squeeze": 20,
        "FO_Sniper": 10,
        "Momentum": 30,
        "EMA_Trend": 21,
        "Pattern_Rec": 3,
        "Support_Resist": 50,
        "Volume_Profile": 100,
        "Ichimoku": 52,
        "RSI_Divergence": 50,
        "BB_Reversion": 20,
        "Mkt_Structure": 11,
        "Vol_Explosion": 12,
        "Momentum_Burst": 10,
    }.get(name, 30)


def _to_float(x, default=0.0):
    try:
        return float(x)
    except Exception:
        return float(default)


def _compute_setup_progress(name: str, action: str, signal: str, payload: dict) -> tuple[int, str]:
    if action in ("BUY", "SELL"):
        return 100, "signal-confirmed"

    sig_up = str(signal or "").upper()
    sig_lo = str(signal or "").lower()
    if "NO_DATA" in sig_up:
        return 0, "insufficient-data"

    if name == "Mkt_Structure":
        score = _to_float(payload.get("score", 50), 50)
        phase = str(payload.get("phase", "Choppy"))
        progress = int(max(0, min(99, round(abs(score - 50) * 2))))
        if phase != "Choppy":
            progress = max(progress, 35)
        return progress, f"phase={phase},score={score:.0f}"

    if name == "Vol_Explosion":
        vol_r = _to_float(payload.get("vol_ratio", 0), 0)
        pct = abs(_to_float(payload.get("pct_chg", 0), 0))
        progress = int(max(0, min(99, round(min(60, (vol_r / 2.5) * 60) + min(39, (pct / 5.0) * 39)))))
        return progress, f"vol={vol_r:.2f}x,move={pct:.2f}%"

    if name == "Momentum_Burst":
        move = abs(_to_float(payload.get("total_move", 0), 0))
        vol_r = _to_float(payload.get("vol_ratio", 0), 0)
        progress = int(max(0, min(99, round(min(60, (move / 8.0) * 60) + min(39, (vol_r / 1.5) * 39)))))
        return progress, f"move={move:.2f}%,vol={vol_r:.2f}x"

    if "watch" in sig_lo:
        return 75, "watch-zone"
    if "squeez" in sig_lo:
        return 60, "compression-building"
    if "monitor" in sig_lo:
        return 45, "monitoring"
    if "loading" in sig_lo:
        return 20, "loading"
    return 35, "conditions-partial"


def _derive_status(action: str, signal: str, rows_processed: int, required_rows: int, data_age_min: float, error: str) -> str:
    if error:
        return "ERROR"
    if rows_processed < required_rows:
        return "BLOCKED"
    if data_age_min is not None and data_age_min > 30:
        return "BLOCKED"
    if action in ("BUY", "SELL"):
        return "ACTIVE_SIGNAL"
    sig_lo = str(signal or "").lower()
    if ("no_data" in sig_lo) or ("insufficient" in sig_lo) or ("loading" in sig_lo):
        return "BLOCKED"
    return "WAITING"


def _derive_input_health(rows_processed: int, required_rows: int, data_age_min: float, signal: str) -> tuple[str, str]:
    if rows_processed <= 0:
        return "MISSING", "no rows received"
    sig_up = str(signal or "").upper()
    if "NO_DATA" in sig_up:
        return "MISSING", "strategy returned NO_DATA"
    if rows_processed < required_rows:
        return "INSUFFICIENT_ROWS", f"{rows_processed}/{required_rows} rows"
    if data_age_min is not None and data_age_min > 30:
        return "STALE", f"data age {data_age_min:.1f} min"
    return "FRESH", "input meets row and freshness requirements"


def _derive_execution_health(error: str, runtime_ms: float, last_started_age_s: float, last_completed_age_s: float, in_progress: bool) -> tuple[str, str]:
    if error:
        return "ERROR", error
    if in_progress and last_started_age_s is not None and last_started_age_s > _STRATEGY_STUCK_SEC:
        return "STUCK", f"started {last_started_age_s:.1f}s ago and not completed"
    if last_completed_age_s is not None and last_completed_age_s > _STRATEGY_FREEZE_GAP_SEC:
        return "FROZEN", f"last completion {last_completed_age_s:.1f}s ago"
    if runtime_ms >= _STRATEGY_SLOW_MS:
        return "SLOW", f"runtime {runtime_ms:.2f} ms"
    return "HEALTHY", f"runtime {runtime_ms:.2f} ms"


def get_current_execution_health(diag: dict, now: float = None) -> dict:
    """
    Shared dynamic resolver for execution health from timestamps + runtime + error.
    Use this in UI and backend consumers to keep health semantics identical.
    """
    _now = float(now) if now is not None else time.time()
    last_started_ts = float(diag.get("last_started_ts", 0) or 0)
    last_completed_ts = float(diag.get("last_completed_ts", 0) or 0)
    runtime_ms = _to_float(diag.get("runtime_ms", 0), 0)
    error = str(diag.get("error", "") or "")

    last_started_age_s = (_now - last_started_ts) if last_started_ts else None
    last_completed_age_s = (_now - last_completed_ts) if last_completed_ts else None
    in_progress = bool(last_started_ts and (not last_completed_ts or last_started_ts > last_completed_ts))

    health, reason = _derive_execution_health(
        error,
        runtime_ms,
        last_started_age_s=last_started_age_s,
        last_completed_age_s=last_completed_age_s,
        in_progress=in_progress,
    )

    return {
        "execution_health": health,
        "execution_reason": reason,
        "last_started_age_s": round(last_started_age_s, 3) if last_started_age_s is not None else None,
        "last_completed_age_s": round(last_completed_age_s, 3) if last_completed_age_s is not None else None,
        "in_progress": in_progress,
        "idle_since_last_completion_s": round(last_completed_age_s, 3) if last_completed_age_s is not None else None,
    }


def _build_missing_distance(name: str, status: str, payload: dict, rows_processed: int, required_rows: int) -> tuple[str, str]:
    if status == "ERROR":
        return "exception thrown", "n/a"
    if rows_processed < required_rows:
        return f"requires >= {required_rows} rows (have {rows_processed})", str(required_rows - rows_processed)

    if name == "Vol_Explosion":
        vol_r = _to_float(payload.get("vol_ratio", 0), 0)
        pct = abs(_to_float(payload.get("pct_chg", 0), 0))
        vol_need = max(0.0, 2.5 - vol_r)
        pct_need = max(0.0, 5.0 - pct)
        if vol_need > 0 or pct_need > 0:
            return f"vol >= 2.5x, move >= 5.0%", f"vol +{vol_need:.2f}x / move +{pct_need:.2f}%"

    if name == "Momentum_Burst":
        move = abs(_to_float(payload.get("total_move", 0), 0))
        vol_r = _to_float(payload.get("vol_ratio", 0), 0)
        move_need = max(0.0, 8.0 - move)
        vol_need = max(0.0, 1.5 - vol_r)
        if move_need > 0 or vol_need > 0:
            return "move >= 8.0%, vol >= 1.5x", f"move +{move_need:.2f}% / vol +{vol_need:.2f}x"

    if name == "Mkt_Structure":
        score = _to_float(payload.get("score", 50), 50)
        if score >= 50:
            dist = max(0.0, 65.0 - score)
            return "markup/accumulation confirmation", f"score +{dist:.1f} to bullish trigger"
        dist = max(0.0, score - 35.0)
        return "markdown/distribution confirmation", f"score -{dist:.1f} to bearish trigger"

    return "conditions not fully aligned", "n/a"


def _phase2b_enrich(name: str, df: pd.DataFrame, action: str, payload: dict) -> dict:
    """Per-strategy condition instrumentation used only for diagnostics."""
    if df is None or df.empty:
        return {}

    def _clip(v, lo=0.0, hi=100.0):
        return max(lo, min(hi, float(v)))

    try:
        data = df.copy()
        close = _to_float(data["close"].iloc[-1], 0)

        if name == "EMA_Trend":
            data["ema_fast"] = data["close"].ewm(span=9, adjust=False).mean()
            data["ema_slow"] = data["close"].ewm(span=21, adjust=False).mean()
            cf, cs = _to_float(data["ema_fast"].iloc[-1]), _to_float(data["ema_slow"].iloc[-1])
            pf, ps = _to_float(data["ema_fast"].iloc[-2]), _to_float(data["ema_slow"].iloc[-2])
            gap_prev = pf - ps
            gap_curr = cf - cs
            # Exact mirror of trigger: only EMA cross state matters.
            bull_cross = (pf <= ps and cf > cs)
            bear_cross = (pf >= ps and cf < cs)
            bull_dist = max(0.0, cs - cf)
            bear_dist = max(0.0, cf - cs)
            atr = _to_float(calculate_atr(data, 14).iloc[-1], max(abs(close) * 0.001, 1e-3))
            bull = 100.0 if bull_cross else max(0.0, 90.0 - 60.0 * (bull_dist / max(atr, 1e-9)))
            bear = 100.0 if bear_cross else max(0.0, 90.0 - 60.0 * (bear_dist / max(atr, 1e-9)))
            bias = "BULLISH" if bull > bear + 6 else "BEARISH" if bear > bull + 6 else "NEUTRAL"
            miss = []
            if bias == "BULLISH":
                if not bull_cross:
                    miss.append("prev EMA9 <= EMA21 and current EMA9 > EMA21")
            elif bias == "BEARISH":
                if not bear_cross:
                    miss.append("prev EMA9 >= EMA21 and current EMA9 < EMA21")
            if bias == "BULLISH":
                dist = f"EMA9 needs +{bull_dist:.4f} points to cross above EMA21"
            elif bias == "BEARISH":
                dist = f"EMA9 needs -{bear_dist:.4f} points to cross below EMA21"
            else:
                dist = f"Cross distance up/down: {bull_dist:.4f}/{bear_dist:.4f}"
            return {
                "setup_progress": 100 if action in ("BUY", "SELL") else int(round(_clip(max(bull, bear)))),
                "direction_bias": bias,
                "missing_conditions": ", ".join(miss) if miss else "none",
                "distance_to_signal": dist,
                "conditions": {
                    "ema_fast": round(cf, 4), "ema_slow": round(cs, 4),
                    "gap_prev": round(gap_prev, 5), "gap_curr": round(gap_curr, 5),
                    "bull_cross": bool(bull_cross), "bear_cross": bool(bear_cross),
                },
                "setup_note": "ema-conditions",
            }

        if name == "FO_Sniper":
            data["ema9"] = data["close"].ewm(span=9, adjust=False).mean()
            data["vol_sma"] = data["volume"].rolling(window=10).mean().shift(1)
            cc, pc = _to_float(data["close"].iloc[-1]), _to_float(data["close"].iloc[-2])
            ce, pe = _to_float(data["ema9"].iloc[-1]), _to_float(data["ema9"].iloc[-2])
            vol_r = _to_float(data["volume"].iloc[-1]) / max(_to_float(data["vol_sma"].iloc[-1], 1.0), 1e-9)
            bull_cross = (pc <= pe and cc > ce)
            bear_cross = (pc >= pe and cc < ce)
            bull = 55.0 * (1 if bull_cross else 0) + 25.0 * min(1.0, vol_r / 1.5) + 20.0 * (1 if cc > ce else 0)
            bear = 55.0 * (1 if bear_cross else 0) + 25.0 * min(1.0, vol_r / 1.5) + 20.0 * (1 if cc < ce else 0)
            bias = "BULLISH" if bull > bear + 6 else "BEARISH" if bear > bull + 6 else "NEUTRAL"
            miss = []
            if bias == "BULLISH" and not bull_cross: miss.append("bullish EMA cross")
            if bias == "BEARISH" and not bear_cross: miss.append("bearish EMA cross")
            if vol_r < 1.5: miss.append("volume burst >= 1.5x")
            return {
                "setup_progress": 100 if action in ("BUY", "SELL") else int(round(_clip(max(bull, bear)))),
                "direction_bias": bias,
                "missing_conditions": ", ".join(miss) if miss else "none",
                "distance_to_signal": f"vol +{max(0.0, 1.50 - vol_r):.2f}x",
                "conditions": {"vol_ratio": round(vol_r, 3), "bull_cross": bool(bull_cross), "bear_cross": bool(bear_cross), "price_vs_ema": round(cc - ce, 4)},
                "setup_note": "ema-cross-volume",
            }

        if name == "Vol_Squeeze":
            data["atr20"] = calculate_atr(data, 20)
            data["sma20"] = data["close"].rolling(20).mean()
            bb_upper = data["sma20"] + (2 * data["close"].rolling(20).std())
            kc_upper = data["sma20"] + (1.5 * data["atr20"])
            data["squeeze"] = bb_upper < kc_upper
            sq_prev = bool(data["squeeze"].iloc[-2])
            sq_now = bool(data["squeeze"].iloc[-1])
            cc = _to_float(data["close"].iloc[-1])
            sma = _to_float(data["sma20"].iloc[-1], cc)
            bias = "BULLISH" if cc > sma else "BEARISH" if cc < sma else "NEUTRAL"
            released = (sq_prev and (not sq_now))
            # Fidelity to trigger sequence: prev squeeze, current release, then direction.
            if released:
                progress = 95
            elif sq_now:
                progress = 70
            else:
                progress = 15
            miss = []
            if not sq_prev:
                miss.append("previous candle in squeeze")
            if sq_now:
                miss.append("current candle squeeze release")
            if released and cc == sma:
                miss.append("directional close vs SMA20")
            return {
                "setup_progress": 100 if action in ("BUY", "SELL") else int(_clip(progress)),
                "direction_bias": bias,
                "missing_conditions": ", ".join(miss) if miss else "none",
                "distance_to_signal": (
                    "await release (BB exits KC)" if sq_now else
                    "need prior squeeze formation" if not sq_prev else
                    f"close needs {'above' if bias != 'BEARISH' else 'below'} SMA20 by >0"
                ),
                "conditions": {
                    "squeeze_prev": sq_prev,
                    "squeeze_now": sq_now,
                    "released": released,
                    "close_vs_sma20": round(cc - sma, 4),
                },
                "setup_note": "compression-release",
            }

        if name == "Momentum":
            data["macd"] = data["close"].ewm(span=12).mean() - data["close"].ewm(span=26).mean()
            data["sig"] = data["macd"].ewm(span=9).mean()
            cm, pm = _to_float(data["macd"].iloc[-1]), _to_float(data["macd"].iloc[-2])
            cs, ps = _to_float(data["sig"].iloc[-1]), _to_float(data["sig"].iloc[-2])
            gap = cm - cs
            bull_cross = (pm <= ps and cm > cs)
            bear_cross = (pm >= ps and cm < cs)
            bull = 55.0 * (1 if bull_cross else 0) + 30.0 * min(1.0, max(0.0, gap) / 0.15) + 15.0 * (1 if cm > pm else 0)
            bear = 55.0 * (1 if bear_cross else 0) + 30.0 * min(1.0, max(0.0, -gap) / 0.15) + 15.0 * (1 if cm < pm else 0)
            bias = "BULLISH" if bull > bear + 6 else "BEARISH" if bear > bull + 6 else "NEUTRAL"
            miss = []
            if bias == "BULLISH" and not bull_cross: miss.append("MACD bullish cross")
            if bias == "BEARISH" and not bear_cross: miss.append("MACD bearish cross")
            return {
                "setup_progress": 100 if action in ("BUY", "SELL") else int(round(_clip(max(bull, bear)))),
                "direction_bias": bias,
                "missing_conditions": ", ".join(miss) if miss else "none",
                "distance_to_signal": f"macd-signal gap {abs(gap):.4f}",
                "conditions": {"macd": round(cm, 5), "signal": round(cs, 5), "gap": round(gap, 5), "macd_slope": round(cm - pm, 5)},
                "setup_note": "macd-crossover",
            }

        if name == "Pattern_Rec":
            c = data.iloc[-1]
            p = data.iloc[-2]
            body = abs(_to_float(c["close"]) - _to_float(c["open"]))
            tr = max(1e-9, _to_float(c["high"]) - _to_float(c["low"]))
            uw = _to_float(c["high"]) - max(_to_float(c["open"]), _to_float(c["close"]))
            lw = min(_to_float(c["open"]), _to_float(c["close"])) - _to_float(c["low"])
            lw_r, uw_r, body_r = lw / tr, uw / tr, body / tr
            bull_pin = lw_r >= 0.75 and body_r <= 0.25 and _to_float(c["close"]) > _to_float(c["open"])
            bear_pin = uw_r >= 0.75 and body_r <= 0.25 and _to_float(c["close"]) < _to_float(c["open"])
            # Exact mirror of strategy engulfing checks.
            bull_eng = (
                _to_float(c["close"]) > _to_float(p["open"]) and
                _to_float(c["open"]) < _to_float(p["close"]) and
                _to_float(c["open"]) < _to_float(p["low"])
            )
            bear_eng = (
                _to_float(c["close"]) < _to_float(p["open"]) and
                _to_float(c["open"]) > _to_float(p["close"]) and
                _to_float(c["open"]) > _to_float(p["high"])
            )
            bull = max(85.0 if bull_pin else 0.0, 80.0 if bull_eng else 0.0, min(70.0, (lw_r / 0.75) * 70.0))
            bear = max(85.0 if bear_pin else 0.0, 80.0 if bear_eng else 0.0, min(70.0, (uw_r / 0.75) * 70.0))
            bias = "BULLISH" if bull > bear + 8 else "BEARISH" if bear > bull + 8 else "NEUTRAL"
            return {
                "setup_progress": 100 if action in ("BUY", "SELL") else int(round(_clip(max(bull, bear)))),
                "direction_bias": bias,
                "missing_conditions": "full pattern confirmation" if action == "WAIT" else "none",
                "distance_to_signal": f"wick ratios L:{lw_r:.2f} U:{uw_r:.2f}",
                "conditions": {
                    "bull_pin": bull_pin,
                    "bear_pin": bear_pin,
                    "bull_engulf": bool(bull_eng),
                    "bear_engulf": bool(bear_eng),
                    "body_ratio": round(body_r, 3),
                },
                "setup_note": "candlestick-pattern",
            }

        if name == "Support_Resist":
            lb = data.tail(50)
            cc = _to_float(data["close"].iloc[-1])
            ch = _to_float(data["high"].iloc[-1])
            cl = _to_float(data["low"].iloc[-1])
            atr = _to_float(calculate_atr(data, 14).iloc[-1], 0.0)
            highs = [_to_float(lb.iloc[i]["high"]) for i in range(1, len(lb)-1) if _to_float(lb.iloc[i]["high"]) > _to_float(lb.iloc[i-1]["high"]) and _to_float(lb.iloc[i]["high"]) > _to_float(lb.iloc[i+1]["high"])]
            lows = [_to_float(lb.iloc[i]["low"]) for i in range(1, len(lb)-1) if _to_float(lb.iloc[i]["low"]) < _to_float(lb.iloc[i-1]["low"]) and _to_float(lb.iloc[i]["low"]) < _to_float(lb.iloc[i+1]["low"])]
            res_price = min(highs, key=lambda x: abs(x - cc)) if highs else None
            sup_price = min(lows, key=lambda x: abs(x - cc)) if lows else None
            nr = abs(ch - res_price) if res_price is not None else 999999.0
            ns = abs(cl - sup_price) if sup_price is not None else 999999.0
            near_res = nr <= max(atr * 0.25, 1e-9) if res_price is not None else False
            near_sup = ns <= max(atr * 0.25, 1e-9) if sup_price is not None else False
            bullish_candle = _to_float(data["close"].iloc[-1]) > _to_float(data["open"].iloc[-1])
            bearish_candle = _to_float(data["close"].iloc[-1]) < _to_float(data["open"].iloc[-1])
            sup_reject = (sup_price is not None) and ((cc - sup_price) >= (0.1 * atr))
            res_reject = (res_price is not None) and ((res_price - cc) >= (0.1 * atr))
            bull = 40.0 * (1 if near_sup else 0) + 30.0 * (1 if bullish_candle else 0) + 30.0 * (1 if sup_reject else 0)
            bear = 40.0 * (1 if near_res else 0) + 30.0 * (1 if bearish_candle else 0) + 30.0 * (1 if res_reject else 0)
            bias = "BULLISH" if bull > bear + 6 else "BEARISH" if bear > bull + 6 else "NEUTRAL"
            sup_need = max(0.0, (0.1 * atr) - ((cc - sup_price) if sup_price is not None else 0.0))
            res_need = max(0.0, (0.1 * atr) - ((res_price - cc) if res_price is not None else 0.0))
            return {
                "setup_progress": 100 if action in ("BUY", "SELL") else int(round(_clip(max(bull, bear)))),
                "direction_bias": bias,
                "missing_conditions": "rejection/bounce confirmation" if action == "WAIT" else "none",
                "distance_to_signal": (
                    f"support: proximity +{max(0.0, ns - atr*0.25):.4f}, rejection +{sup_need:.4f}; "
                    f"resistance: proximity +{max(0.0, nr - atr*0.25):.4f}, rejection +{res_need:.4f}"
                ),
                "conditions": {
                    "near_support": near_sup,
                    "near_resistance": near_res,
                    "support_rejection_ok": bool(sup_reject),
                    "resistance_rejection_ok": bool(res_reject),
                    "atr": round(atr, 4),
                    "support_dist_from_low": round(ns, 4),
                    "resistance_dist_from_high": round(nr, 4),
                },
                "setup_note": "level-rejection",
            }

        if name == "Volume_Profile":
            recent = data.tail(100)
            pmin, pmax = _to_float(recent["low"].min()), _to_float(recent["high"].max())
            bucket_size = (pmax - pmin) / 50 if pmax > pmin else 1.0
            cc = _to_float(data["close"].iloc[-1])
            buckets = {}
            for _, row in recent.iterrows():
                b = int((_to_float(row["close"]) - pmin) / bucket_size) if bucket_size > 0 else 0
                bp = pmin + b * bucket_size
                buckets[bp] = buckets.get(bp, 0.0) + _to_float(row.get("volume", 0.0), 0.0)
            poc = max(buckets, key=buckets.get) if buckets else cc
            pc = _to_float(data["close"].iloc[-2])
            vol_r = _to_float(data["volume"].iloc[-1]) / max(_to_float(data["volume"].tail(20).mean(), 1.0), 1e-9)
            bull = 50.0 * (1 if cc > poc else 0) + 30.0 * min(1.0, vol_r / 1.5) + 20.0 * (1 if pc <= poc else 0)
            bear = 50.0 * (1 if cc < poc else 0) + 30.0 * min(1.0, vol_r / 1.5) + 20.0 * (1 if pc >= poc else 0)
            bias = "BULLISH" if bull > bear + 6 else "BEARISH" if bear > bull + 6 else "NEUTRAL"
            return {
                "setup_progress": 100 if action in ("BUY", "SELL") else int(round(_clip(max(bull, bear)))),
                "direction_bias": bias,
                "missing_conditions": "volume breakout >= 1.5x" if vol_r < 1.5 else "none",
                "distance_to_signal": f"|close-poc| {abs(cc-poc):.2f}, vol +{max(0.0, 1.5-vol_r):.2f}x",
                "conditions": {"poc": round(_to_float(poc), 4), "vol_ratio": round(vol_r, 3), "price_minus_poc": round(cc - _to_float(poc), 4)},
                "setup_note": "poc-breakout",
            }

        if name == "Ichimoku":
            data["tenkan"] = (data["high"].rolling(9).max() + data["low"].rolling(9).min()) / 2
            data["kijun"] = (data["high"].rolling(26).max() + data["low"].rolling(26).min()) / 2
            data["ssa"] = ((data["tenkan"] + data["kijun"]) / 2).shift(26)
            data["ssb"] = ((data["high"].rolling(52).max() + data["low"].rolling(52).min()) / 2).shift(26)
            c = data.iloc[-1]
            p = data.iloc[-2]
            cloud_top = max(_to_float(c["ssa"], _to_float(c["close"])), _to_float(c["ssb"], _to_float(c["close"])))
            cloud_bot = min(_to_float(c["ssa"], _to_float(c["close"])), _to_float(c["ssb"], _to_float(c["close"])))
            cc = _to_float(c["close"])
            tk, kj = _to_float(c["tenkan"], cc), _to_float(c["kijun"], cc)
            ptk, pkj = _to_float(p["tenkan"], tk), _to_float(p["kijun"], kj)
            bull = 40.0 * (1 if cc > cloud_top else 0) + 35.0 * (1 if tk > kj else 0) + 25.0 * (1 if ptk <= pkj and tk > kj else 0)
            bear = 40.0 * (1 if cc < cloud_bot else 0) + 35.0 * (1 if tk < kj else 0) + 25.0 * (1 if ptk >= pkj and tk < kj else 0)
            bias = "BULLISH" if bull > bear + 6 else "BEARISH" if bear > bull + 6 else "NEUTRAL"
            return {
                "setup_progress": 100 if action in ("BUY", "SELL") else int(round(_clip(max(bull, bear)))),
                "direction_bias": bias,
                "missing_conditions": "cloud break + tenkan/kijun cross" if action == "WAIT" else "none",
                "distance_to_signal": f"to cloud top {max(0.0, cloud_top-cc):.2f} / bottom {max(0.0, cc-cloud_bot):.2f}",
                "conditions": {"tenkan": round(tk, 4), "kijun": round(kj, 4), "cloud_top": round(cloud_top, 4), "cloud_bottom": round(cloud_bot, 4)},
                "setup_note": "cloud-structure",
            }

        if name == "RSI_Divergence":
            delta = data["close"].diff()
            gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
            loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
            rs = gain / (loss + 1e-10)
            data["rsi"] = 100 - (100 / (1 + rs))
            r = _to_float(data["rsi"].iloc[-1], 50.0)
            pr = _to_float(data["rsi"].iloc[-2], r)
            bull = 60.0 * min(1.0, max(0.0, (30.0 - r) / 10.0)) + 40.0 * (1 if r > pr else 0)
            bear = 60.0 * min(1.0, max(0.0, (r - 70.0) / 10.0)) + 40.0 * (1 if r < pr else 0)
            bias = "BULLISH" if bull > bear + 6 else "BEARISH" if bear > bull + 6 else "NEUTRAL"
            if 40 <= r <= 60:
                bias = "NEUTRAL"
            return {
                "setup_progress": 100 if action in ("BUY", "SELL") else int(round(_clip(max(bull, bear)))),
                "direction_bias": bias,
                "missing_conditions": "RSI reversal from extreme zone" if action == "WAIT" else "none",
                "distance_to_signal": f"to 30: {max(0.0, r-30):.2f} / to 70: {max(0.0, 70-r):.2f}",
                "conditions": {"rsi": round(r, 3), "rsi_prev": round(pr, 3), "rsi_slope": round(r-pr, 3)},
                "setup_note": "rsi-extreme-reversal",
            }

        if name == "BB_Reversion":
            data["mid"] = data["close"].rolling(20).mean()
            std = data["close"].rolling(20).std()
            data["ub"] = data["mid"] + 2.0 * std
            data["lb"] = data["mid"] - 2.0 * std
            atr = _to_float(calculate_atr(data, 14).iloc[-1], 0.0)
            c = data.iloc[-1]
            p = data.iloc[-2]
            cc = _to_float(c["close"])
            pc = _to_float(p["close"])
            low, high = _to_float(c["low"]), _to_float(c["high"])
            lb, ub = _to_float(c["lb"], cc), _to_float(c["ub"], cc)
            bull_touch = low <= lb
            bear_touch = high >= ub
            bull_reject = cc > (lb + atr * 0.2)
            bear_reject = cc < (ub - atr * 0.2)
            bull_prev_ok = pc > lb
            bear_prev_ok = pc < ub
            bull = 35.0 * (1 if bull_touch else 0) + 35.0 * (1 if bull_reject else 0) + 30.0 * (1 if bull_prev_ok else 0)
            bear = 35.0 * (1 if bear_touch else 0) + 35.0 * (1 if bear_reject else 0) + 30.0 * (1 if bear_prev_ok else 0)
            bias = "BULLISH" if bull > bear + 6 else "BEARISH" if bear > bull + 6 else "NEUTRAL"
            return {
                "setup_progress": 100 if action in ("BUY", "SELL") else int(round(_clip(max(bull, bear)))),
                "direction_bias": bias,
                "missing_conditions": "band touch + rejection candle" if action == "WAIT" else "none",
                "distance_to_signal": (
                    f"BUY needs touch:{'ok' if bull_touch else f'+{max(0.0, low-lb):.4f}'} "
                    f"reject:{'ok' if bull_reject else f'+{max(0.0, (lb + 0.2*atr) - cc):.4f}'} "
                    f"prev_close>{'ok' if bull_prev_ok else 'missing'}; "
                    f"SELL needs touch:{'ok' if bear_touch else f'+{max(0.0, ub-high):.4f}'} "
                    f"reject:{'ok' if bear_reject else f'+{max(0.0, cc - (ub - 0.2*atr)):.4f}'} "
                    f"prev_close<{'ok' if bear_prev_ok else 'missing'}"
                ),
                "conditions": {
                    "touch_lb": bull_touch,
                    "touch_ub": bear_touch,
                    "reject_lb": bull_reject,
                    "reject_ub": bear_reject,
                    "prev_close_gt_lb": bull_prev_ok,
                    "prev_close_lt_ub": bear_prev_ok,
                    "atr": round(atr, 4),
                },
                "setup_note": "band-reversion",
            }

        if name == "Mkt_Structure":
            score = _to_float(payload.get("score", 50), 50)
            phase = str(payload.get("phase", "Choppy"))
            if phase in ("Markup", "Accumulation"):
                bias = "BULLISH"
            elif phase in ("Markdown", "Distribution"):
                bias = "BEARISH"
            else:
                bias = "NEUTRAL"
            return {"direction_bias": bias}

        if name == "Vol_Explosion":
            pct = _to_float(payload.get("pct_chg", 0), 0)
            if pct > 0.5:
                bias = "BULLISH"
            elif pct < -0.5:
                bias = "BEARISH"
            else:
                bias = "NEUTRAL"
            return {"direction_bias": bias}

        if name == "Momentum_Burst":
            move = _to_float(payload.get("total_move", 0), 0)
            if move > 1.0:
                bias = "BULLISH"
            elif move < -1.0:
                bias = "BEARISH"
            else:
                bias = "NEUTRAL"
            return {"direction_bias": bias}

    except Exception:
        return {}

    return {}


def _run_strategy_diag(name: str, strategy_fn, df: pd.DataFrame, data_age_min: float = None) -> dict:
    started = time.time()
    _hb = _STRATEGY_HEARTBEAT.get(name, {}) or {}
    prev_started_ts = _hb.get("last_started_ts")
    prev_completed_ts = _hb.get("last_completed_ts")
    _STRATEGY_HEARTBEAT[name] = {
        "last_started_ts": started,
        "last_completed_ts": prev_completed_ts,
    }

    started_age_s = (started - prev_started_ts) if prev_started_ts is not None else None
    completed_age_s_at_start = (started - prev_completed_ts) if prev_completed_ts is not None else None
    was_in_progress = (prev_started_ts is not None and (prev_completed_ts is None or prev_started_ts > prev_completed_ts))
    rows_processed = int(len(df)) if df is not None else 0
    required_rows = _required_rows_for_strategy(name)

    action = "WAIT"
    signal = "NO_DATA"
    payload = {}
    error = ""

    try:
        raw = strategy_fn(df)
        if isinstance(raw, (tuple, list)):
            signal = str(raw[0]) if len(raw) >= 1 else ""
            action = _normalize_action(raw[1] if len(raw) >= 2 else "WAIT")
        elif isinstance(raw, dict):
            signal = str(raw.get("signal", ""))
            action = _normalize_action(raw.get("action", "WAIT"))
            payload = {k: v for k, v in raw.items() if k not in ("signal", "action")}
        else:
            signal = str(raw)
            action = "WAIT"
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        signal = f"ERROR: {error}"
        action = "WAIT"

    finished = time.time()
    _STRATEGY_HEARTBEAT[name] = {
        "last_started_ts": started,
        "last_completed_ts": finished,
    }
    runtime_ms = round((finished - started) * 1000.0, 3)
    status = _derive_status(action, signal, rows_processed, required_rows, data_age_min, error)
    setup_progress, progress_note = _compute_setup_progress(name, action, signal, payload)
    missing_conditions, distance_to_signal = _build_missing_distance(
        name, status, payload, rows_processed, required_rows
    )
    input_health, input_reason = _derive_input_health(rows_processed, required_rows, data_age_min, signal)
    _dyn = get_current_execution_health(
        {
            "last_started_ts": started,
            "last_completed_ts": finished,
            "runtime_ms": runtime_ms,
            "error": error,
        },
        now=finished,
    )
    execution_health = _dyn.get("execution_health", "HEALTHY")
    execution_reason = _dyn.get("execution_reason", "")

    direction_bias = "NEUTRAL"
    if action == "BUY":
        direction_bias = "BULLISH"
    elif action == "SELL":
        direction_bias = "BEARISH"

    # Phase 2B: strategy-specific condition instrumentation.
    _p2b = _phase2b_enrich(name, df, action, payload)
    if _p2b:
        if "setup_progress" in _p2b:
            setup_progress = int(max(0, min(100, _p2b.get("setup_progress", setup_progress))))
        if "setup_note" in _p2b:
            progress_note = str(_p2b.get("setup_note", progress_note))
        if "direction_bias" in _p2b:
            direction_bias = str(_p2b.get("direction_bias", direction_bias)).upper()
        if "missing_conditions" in _p2b:
            missing_conditions = str(_p2b.get("missing_conditions", missing_conditions))
        if "distance_to_signal" in _p2b:
            distance_to_signal = str(_p2b.get("distance_to_signal", distance_to_signal))
        for _k, _v in _p2b.items():
            if _k not in ("setup_progress", "setup_note", "direction_bias", "missing_conditions", "distance_to_signal"):
                payload[_k] = _v

    return {
        "signal": signal,
        "action": action,
        **payload,
        "status": status,
        "input_health": input_health,
        "input_reason": input_reason,
        "execution_health": execution_health,
        "execution_reason": execution_reason,
        "last_started_ts": started,
        "last_completed_ts": finished,
        "last_execution_ts": finished,
        "last_execution_age_s": 0.0,
        "last_started_age_s": 0.0,
        "last_completed_age_s": 0.0,
        "idle_since_last_completion_s": round(completed_age_s_at_start, 3) if completed_age_s_at_start is not None else None,
        "was_in_progress": bool(was_in_progress),
        "previous_start_age_s": round(started_age_s, 3) if started_age_s is not None else None,
        "runtime_ms": runtime_ms,
        "rows_processed": rows_processed,
        "required_rows": required_rows,
        "data_age_min": round(float(data_age_min), 3) if data_age_min is not None else None,
        "setup_progress": int(max(0, min(100, setup_progress))),
        "setup_note": progress_note,
        "direction_bias": direction_bias,
        "missing_conditions": missing_conditions,
        "distance_to_signal": distance_to_signal,
        "error": error,
    }


def master_algo_brain_v2(df):
    """Enhanced Master Algorithm — 13 Strategies including Volume Explosion + Momentum Burst"""
    if df.empty or len(df) < 30:
        return {"signal": "NO DATA", "action": "WAIT", "spot": 0, "matrix": {}}
    curr_close = df['close'].iloc[-1]

    data_age_min = None
    try:
        last_ts = pd.Timestamp(df.index[-1])
        now_ts = pd.Timestamp.now(tz=last_ts.tz) if getattr(last_ts, "tz", None) else pd.Timestamp.now()
        data_age_min = max(0.0, (now_ts - last_ts).total_seconds() / 60.0)
    except Exception:
        data_age_min = None

    # Strategies 1-10
    sq_result  = _run_strategy_diag("Vol_Squeeze", apply_volatility_squeeze, df, data_age_min)
    sn_result  = _run_strategy_diag("FO_Sniper", apply_fo_sniper, df, data_age_min)
    mr_result  = _run_strategy_diag("Momentum", apply_momentum_rider, df, data_age_min)
    em_result  = _run_strategy_diag("EMA_Trend", apply_ema_crossover, df, data_age_min)
    pr_result  = _run_strategy_diag("Pattern_Rec", apply_pattern_recognition, df, data_age_min)
    sr_result  = _run_strategy_diag("Support_Resist", apply_support_resistance, df, data_age_min)
    vp_result  = _run_strategy_diag("Volume_Profile", apply_volume_profile, df, data_age_min)
    ich_result = _run_strategy_diag("Ichimoku", apply_ichimoku, df, data_age_min)
    rsi_result = _run_strategy_diag("RSI_Divergence", apply_rsi_divergence, df, data_age_min)
    bb_result  = _run_strategy_diag("BB_Reversion", apply_bollinger_mean_reversion, df, data_age_min)

    # Strategy 11 — Market Structure Engine
    def _run_market_structure(_df):
        from market_intelligence import structure_signal
        return structure_signal(_df)

    ms_result = _run_strategy_diag("Mkt_Structure", _run_market_structure, df, data_age_min)
    ms_summary = ms_result.get("summary", "")
    ms_breakout = ms_result.get("breakout", {"alert": False})

    # Strategy 12 — Volume Explosion (catches first candle of explosive moves)
    ve_result = _run_strategy_diag("Vol_Explosion", apply_volume_explosion, df, data_age_min)

    # Strategy 13 — Momentum Burst (catches sustained multi-candle directional moves)
    mb_result = _run_strategy_diag("Momentum_Burst", lambda _df: apply_momentum_burst(_df, lookback=5), df, data_age_min)

    sq_act = sq_result.get("action", "WAIT")
    sn_act = sn_result.get("action", "WAIT")
    mr_act = mr_result.get("action", "WAIT")
    em_act = em_result.get("action", "WAIT")
    pr_act = pr_result.get("action", "WAIT")
    sr_act = sr_result.get("action", "WAIT")
    vp_act = vp_result.get("action", "WAIT")
    ich_act = ich_result.get("action", "WAIT")
    rsi_act = rsi_result.get("action", "WAIT")
    bb_act = bb_result.get("action", "WAIT")
    ms_act = ms_result.get("action", "WAIT")
    ve_act = ve_result.get("action", "WAIT")
    mb_act = mb_result.get("action", "WAIT")

    all_actions  = [sq_act, sn_act, mr_act, em_act, pr_act, sr_act,
                    vp_act, ich_act, rsi_act, bb_act, ms_act, ve_act, mb_act]
    buy_signals  = sum(1 for a in all_actions if a == "BUY")
    sell_signals = sum(1 for a in all_actions if a == "SELL")

    matrix = {
        "Vol_Squeeze":    sq_result,
        "FO_Sniper":      sn_result,
        "Momentum":       mr_result,
        "EMA_Trend":      em_result,
        "Pattern_Rec":    pr_result,
        "Support_Resist": sr_result,
        "Volume_Profile": vp_result,
        "Ichimoku":       ich_result,
        "RSI_Divergence": rsi_result,
        "BB_Reversion":   bb_result,
        "Mkt_Structure":  {**ms_result, "breakout": ms_breakout},
        "Vol_Explosion":  ve_result,
        "Momentum_Burst": mb_result,
    }

    base = {
        "spot": curr_close, "matrix": matrix,
        "ms_summary": ms_summary, "ms_phase": ms_result.get("phase", "Choppy"),
        "ms_score": ms_result.get("score", 50), "ms_breakout": ms_breakout,
    }

    n_strats = len(all_actions)
    if buy_signals >= 3:
        return {**base, "strategy": "MULTI-STRAT BUY",
                "signal": f"{buy_signals}/{n_strats} strategies agree — BUY",
                "action": "BUY"}
    if sell_signals >= 3:
        return {**base, "strategy": "MULTI-STRAT SELL",
                "signal": f"{sell_signals}/{n_strats} strategies agree — SELL",
                "action": "SELL"}

    # Single-strategy fast-fire: Vol Explosion or Momentum Burst alone → WATCH alert
    if ve_act in ("BUY","SELL"):
        return {**base, "strategy": f"VOL_EXPLOSION_{ve_act}",
                "signal": ve_result.get("signal", "Vol normal"), "action": "WAIT",   # let dashboard emit WATCH
                "fast_signal": ve_act, "fast_source": "Vol_Explosion"}
    if mb_act in ("BUY","SELL"):
        return {**base, "strategy": f"MOMENTUM_BURST_{mb_act}",
                "signal": mb_result.get("signal", "No burst"), "action": "WAIT",
                "fast_signal": mb_act, "fast_source": "Momentum_Burst"}

    return {**base, "strategy": "Monitoring",
            "signal": f"No consensus (Buy:{buy_signals}, Sell:{sell_signals})",
            "action": "WAIT"}

# Live Options Scanner
def apply_pro_options_sniper(df):
    if df.empty or len(df) < 20:
        return {
            "signal": "NO_DATA",
            "action": "WAIT",
            "analysis_summary": "Not enough data to generate a valid option signal.",
        }

    data = df.copy()
    data['EMA_9'] = data['close'].ewm(span=9, adjust=False).mean()
    data['ATR'] = calculate_atr(data, 14)
    data['ADX'] = calculate_adx(data, 14)
    data['Vol_SMA'] = data['volume'].rolling(window=10).mean().shift(1)

    curr_close = data['close'].iloc[-1]
    prev_close = data['close'].iloc[-2]
    curr_ema = data['EMA_9'].iloc[-1]
    prev_ema = data['EMA_9'].iloc[-2]
    curr_atr = data['ATR'].iloc[-1]
    curr_adx = data['ADX'].iloc[-1]
    curr_vol = data['volume'].iloc[-1]
    avg_vol = data['Vol_SMA'].iloc[-1] if not pd.isna(data['Vol_SMA'].iloc[-1]) else 1.0
    vol_ratio = round(curr_vol / avg_vol, 2) if avg_vol > 0 else 1.0
    price_delta = curr_close - prev_close

    trend_text = "Bullish" if curr_close > curr_ema else "Bearish" if curr_close < curr_ema else "Neutral"
    volume_desc = (
        "Heavy volume build-up" if vol_ratio >= 1.4 else
        "Strong volume" if vol_ratio >= 1.1 else
        "Normal volume" if vol_ratio >= 0.85 else
        "Volume fading"
    )
    if price_delta > 0 and vol_ratio > 1.2:
        order_flow = "Short covering / long build-up"
    elif price_delta > 0 and vol_ratio < 0.85:
        order_flow = "Long unwinding"
    elif price_delta < 0 and vol_ratio > 1.2:
        order_flow = "Short build-up"
    elif price_delta < 0 and vol_ratio < 0.85:
        order_flow = "Profit-taking"
    else:
        order_flow = "Mixed order flow"

    base_sl_dist = round(curr_atr * 1.2, 2)
    initial_sl = round(curr_close - base_sl_dist, 2)

    if prev_close <= prev_ema and curr_close > curr_ema:
        if curr_adx > 30:
            mom, rr = "🔥 HIGH MOMENTUM", 5.0
        elif curr_adx > 20:
            mom, rr = "⚡ RISING MOMENTUM", 3.0
        else:
            mom, rr = "🐢 SLOW MOMENTUM", 1.5

        summary = (
            f"{mom}: {trend_text} bias with {volume_desc}. {order_flow}. "
            f"ADX {curr_adx:.1f}, ATR {curr_atr:.2f}, volume ratio {vol_ratio:.2f}."
        )
        return {
            "signal": f"🚀 PREMIUM AUTO-ENTRY GENERATED",
            "action": "BUY",
            "entry": curr_close,
            "sl": initial_sl,
            "target": round(curr_close + (base_sl_dist * rr), 2),
            "momentum_txt": mom,
            "analysis_summary": summary,
            "trend_text": trend_text,
            "volume_desc": volume_desc,
            "bias_text": order_flow,
            "adx": curr_adx,
            "atr": curr_atr,
            "vol_ratio": vol_ratio,
            "tsl_trigger": round(curr_close + base_sl_dist, 2),
            "tsl_trail": round(curr_atr * 0.8, 2),
            "target_rr": rr,
        }

    summary = (
        f"Waiting for price confirmation. {trend_text} trend, {volume_desc}, {order_flow}. "
        f"ADX {curr_adx:.1f}, ATR {curr_atr:.2f}."
    )
    return {
        "signal": "🟡 PREM WAITING...",
        "action": "WAIT",
        "analysis_summary": summary,
        "trend_text": trend_text,
        "volume_desc": volume_desc,
        "bias_text": order_flow,
        "adx": curr_adx,
        "atr": curr_atr,
        "vol_ratio": vol_ratio,
    }

# ==========================================
# 🚀 FIXED: TRUE OPTIONS PREMIUM BACKTESTER (ALL STRATEGIES)
# ==========================================


def run_hybrid_backtest(
    spot_df,               # NIFTY 50 index candles — used for signal detection
    ce_df,                 # Current-series CE candles — used for option pricing
    pe_df,                 # Current-series PE candles — used for option pricing
    ce_name:  str = "",    # Current CE contract name (used as fallback label)
    pe_name:  str = "",    # Current PE contract name
    max_hold_bars: int = 30,
    sl_multiplier: float = 1.2,
    target_rr:     float = 3.0,
    lot_size:      int = 65,
    lots:          int = 1,
):
    """
    Hybrid backtester: signal detection on NIFTY 50 index, option pricing on CE/PE candles.

    Fixes three bugs in the original single-contract backtester:
    1. More signals: index-based strategy engine sees 30-60 days of index candles
       (FO_Sniper, Vol_Explosion, etc. all work better on index than option data).
    2. Correct entry/exit prices: option premium at each signal timestamp is read
       from the actual CE/PE candle data (AngelOne historical).
    3. Better contract labeling: contract name reflects ATM at signal time using the
       NIFTY spot at that specific bar, not today's spot.
    """
    if spot_df is None or spot_df.empty or len(spot_df) < 30:
        return []

    import re as _re
    import numpy as _np

    # Build a quick timestamp-indexed lookup for CE and PE prices
    _ce_map: dict = {}
    _pe_map: dict = {}
    if ce_df is not None and not ce_df.empty:
        for _ts, _row in ce_df.iterrows():
            _ce_map[_ts] = {
                "open":  float(_row.get("open",  _row.get("close", 0))),
                "close": float(_row.get("close", 0)),
                "high":  float(_row.get("high",  0)),
                "low":   float(_row.get("low",   0)),
            }
    if pe_df is not None and not pe_df.empty:
        for _ts, _row in pe_df.iterrows():
            _pe_map[_ts] = {
                "open":  float(_row.get("open",  _row.get("close", 0))),
                "close": float(_row.get("close", 0)),
                "high":  float(_row.get("high",  0)),
                "low":   float(_row.get("low",   0)),
            }

    def _nearest_bar(price_map: dict, target_ts):
        """Return the price dict for the bar at or just before target_ts."""
        if not price_map:
            return None
        # Exact match first
        if target_ts in price_map:
            return price_map[target_ts]
        # Nearest prior bar
        prior = [ts for ts in sorted(price_map.keys()) if ts <= target_ts]
        return price_map[prior[-1]] if prior else None

    # Pre-compute indicators on the index candles
    data = spot_df.copy()
    data["EMA9"]   = data["close"].ewm(span=9,  adjust=False).mean()
    data["EMA21"]  = data["close"].ewm(span=21, adjust=False).mean()
    data["SMA20"]  = data["close"].rolling(20).mean()
    data["ATR"]    = calculate_atr(data, 14)
    data["ADX"]    = calculate_adx(data, 14)
    data["MACD"]   = data["close"].ewm(span=12).mean() - data["close"].ewm(span=26).mean()
    data["Sig"]    = data["MACD"].ewm(span=9).mean()
    data["VoluSMA"] = data["volume"].rolling(10).mean().shift(1)
    _delta = data["close"].diff()
    _gain  = (_delta.where(_delta > 0, 0)).rolling(window=14).mean()
    _loss  = (-_delta.where(_delta < 0, 0)).rolling(window=14).mean()
    _rs    = _gain / (_loss + 1e-10)
    data["RSI"] = 100 - (100 / (1 + _rs))

    trades   = []
    pending  = None   # (bar_idx, side, strategy, signal, atr, adx)
    active   = None   # current open trade dict

    for i in range(30, len(data)):
        row   = data.iloc[i]
        prev  = data.iloc[i-1]
        bar_ts = data.index[i]
        spot_close = float(row["close"])
        atr    = float(row["ATR"]) if row["ATR"] == row["ATR"] else 1.0
        adx    = float(row["ADX"]) if row["ADX"] == row["ADX"] else 15.0

        # ── Exit active trade ─────────────────────────────────────────────────
        if active is not None:
            side  = active["side"]
            opt_p = _nearest_bar(_ce_map if side == "CE" else _pe_map, bar_ts)
            if opt_p is None:
                # No option data for this bar → carry forward
                active["Bars"] += 1
                if active["Bars"] >= max_hold_bars:
                    _ep = active["Entry"]
                    active["Exit"]        = _ep
                    active["Exit Reason"] = "⏰ TIME (no data)"
                    active["Exit_Time"]   = bar_ts.strftime("%d-%b %H:%M") if hasattr(bar_ts, "strftime") else str(bar_ts)
                    active["Status"]      = "LOSS"
                    active["Profit %"]    = "0.00%"
                    trades.append(active.copy())
                    active = None
                continue

            cur_opt_close = opt_p["close"]
            cur_opt_high  = opt_p["high"]
            cur_opt_low   = opt_p["low"]

            hit_sl  = cur_opt_low  <= active["Stop Loss"]
            hit_tgt = cur_opt_high >= active["Target"]

            def _close_trade(tr, exit_p, reason, ts):
                tr = tr.copy()
                tr["Exit"]         = round(float(exit_p), 2)
                tr["Exit Reason"]  = reason
                tr["Exit_Time"]    = ts.strftime("%d-%b %H:%M") if hasattr(ts, "strftime") else str(ts)
                is_win = exit_p > tr.get("Entry", exit_p)
                if "TARGET" in reason: is_win = True
                if "STOP"   in reason: is_win = False
                tr["Status"]   = "WIN" if is_win else "LOSS"
                entry          = tr.get("Entry", exit_p) or exit_p
                tr["Profit %"] = f"{(exit_p - entry) / entry * 100:+.2f}%" if entry > 0 else "0.00%"
                return tr

            if hit_tgt:
                trades.append(_close_trade(active, active["Target"], "🎯 TARGET", bar_ts))
                active = None
            elif hit_sl:
                trades.append(_close_trade(active, active["Stop Loss"], "🛑 STOP LOSS", bar_ts))
                active = None
            else:
                active["Bars"] += 1
                if active["Bars"] >= max_hold_bars:
                    trades.append(_close_trade(active, cur_opt_close, "⏰ TIME", bar_ts))
                    active = None

        # ── Execute pending entry at OPEN of next bar ─────────────────────────
        if pending is not None and active is None and i == pending["entry_bar"]:
            side       = pending["side"]
            opt_data   = _nearest_bar(_ce_map if side == "CE" else _pe_map, bar_ts)
            if opt_data and opt_data["open"] > 0:
                entry_p   = opt_data["open"]
                sl_dist   = min(pending["atr"] * sl_multiplier, entry_p * 0.10)
                sl_price  = max(entry_p * 0.50, entry_p - sl_dist)   # 50% floor
                tgt_price = entry_p + sl_dist * target_rr
                active = {
                    # Use the actual fetched contract name (ce_name/pe_name).
                    # Previously: generated per-bar ATM labels (e.g. "23250CE" on Jun 9).
                    # But PRICES come from ce_name/pe_name candle data — 24000CE on Jun 9
                    # was ₹16 (deep OTM) while label "23250CE" (ATM) should be ₹180.
                    # Now: label matches pricing source → consistent, readable results.
                    "Contract":      ce_name if side == "CE" else pe_name,
                    "side":          side,
                    "Strategy":      pending["strategy"],
                    "Signal":        pending["signal"],
                    "Entry_Time":    bar_ts.strftime("%d-%b %H:%M") if hasattr(bar_ts, "strftime") else str(bar_ts),
                    "Exit_Time":     "",
                    "Entry":         round(entry_p, 2),
                    "Exit":          None,
                    "Stop Loss":     round(sl_price, 2),
                    "Target":        round(tgt_price, 2),
                    "Status":        "OPEN",
                    "Exit Reason":   "",
                    "Bars":          0,
                    "Entry ADX":     round(pending["adx"], 1),
                    "Vol@Entry":     round(pending["vol_ratio"], 2),
                    "Spot@Entry":    round(pending["spot"], 2),
                }
            pending = None

        # ── Signal detection on INDEX candles ─────────────────────────────────
        if active is not None or pending is not None:
            continue   # already in a trade or pending entry

        # Check individual strategy signals (same as live engine)
        side      = None
        strategy  = None
        signal    = None
        vol_ratio = (float(row["volume"]) / float(row["VoluSMA"])
                     if row["VoluSMA"] and row["VoluSMA"] > 0 else 0)

        # FO_Sniper: EMA crossover + MACD + ADX
        ema_bull = float(prev["EMA9"]) > float(prev["EMA21"]) and float(row["EMA9"]) > float(row["EMA21"])
        ema_bear = float(prev["EMA9"]) < float(prev["EMA21"]) and float(row["EMA9"]) < float(row["EMA21"])
        macd_bull = float(row["MACD"]) > float(row["Sig"]) and float(prev["MACD"]) <= float(prev["Sig"])
        macd_bear = float(row["MACD"]) < float(row["Sig"]) and float(prev["MACD"]) >= float(prev["Sig"])

        if ema_bull and macd_bull and adx >= 18:
            side, strategy, signal = "CE", "FO_Sniper", "🚀 F&O SNIPER BULL"
        elif ema_bear and macd_bear and adx >= 18:
            side, strategy, signal = "PE", "FO_Sniper", "📉 F&O SNIPER BEAR"

        # Vol_Explosion: volume spike + price breakout
        if side is None and vol_ratio >= 2.5:
            bb_break_up  = float(row["close"])  > (float(row["SMA20"]) + 2 * float(data.iloc[i]["close"]) * 0.01)
            bb_break_dn  = float(row["close"])  < (float(row["SMA20"]) - 2 * float(data.iloc[i]["close"]) * 0.01)
            roc_5  = (float(row["close"]) / float(data.iloc[i-5]["close"]) - 1) * 100 if i >= 5 else 0
            if roc_5 > 0.3:
                side, strategy, signal = "CE", "Vol_Explosion", "🔥 VOL BURST BULL"
            elif roc_5 < -0.3:
                side, strategy, signal = "PE", "Vol_Explosion", "🔥 VOL BURST BEAR"

        # Momentum_Burst: 8%+ move over 5 bars (lowered from 15% for index)
        if side is None and i >= 5:
            _roc5 = (float(row["close"]) / float(data.iloc[i-5]["close"]) - 1) * 100
            if _roc5 > 0.5:
                side, strategy, signal = "CE", "Momentum_Burst", "⚡ MOMENTUM BULL"
            elif _roc5 < -0.5:
                side, strategy, signal = "PE", "Momentum_Burst", "⚡ MOMENTUM BEAR"

        # Mkt_Structure: Higher Highs + Higher Lows (last 5 bars)
        if side is None and i >= 10:
            _highs = [float(data.iloc[j]["high"]) for j in range(i-4, i+1)]
            _lows  = [float(data.iloc[j]["low"])  for j in range(i-4, i+1)]
            _hh_hl = all(_highs[k] > _highs[k-1] for k in range(1, len(_highs))) and                      all(_lows[k]  > _lows[k-1]  for k in range(1, len(_lows)))
            _ll_lh = all(_highs[k] < _highs[k-1] for k in range(1, len(_highs))) and                      all(_lows[k]  < _lows[k-1]  for k in range(1, len(_lows)))
            if _hh_hl:
                side, strategy, signal = "CE", "Mkt_Structure", "📈 MARKUP BULL"
            elif _ll_lh:
                side, strategy, signal = "PE", "Mkt_Structure", "📉 MARKDOWN BEAR"

        if side is not None:
            # Queue for entry at open of NEXT bar (no same-candle fill)
            pending = {
                "entry_bar": i + 1,
                "side":      side,
                "strategy":  strategy,
                "signal":    signal,
                "atr":       atr,
                "adx":       adx,
                "vol_ratio": vol_ratio,
                "spot":      spot_close,
            }

    # Close any still-open trade at end of data
    if active is not None:
        last_ts  = data.index[-1]
        opt_d    = _nearest_bar(_ce_map if active["side"] == "CE" else _pe_map, last_ts)
        _exit_p  = round(opt_d["close"], 2) if opt_d else active["Entry"]
        active["Exit"]       = _exit_p
        active["Exit Reason"] = "🔚 END OF DATA"
        active["Exit_Time"]  = last_ts.strftime("%d-%b %H:%M") if hasattr(last_ts, "strftime") else str(last_ts)
        active["Status"]     = "WIN" if _exit_p > active["Entry"] else "LOSS"
        active["Profit %"]   = f"{(_exit_p - active['Entry']) / active['Entry'] * 100:+.2f}%"
        trades.append(active.copy())

    return trades



def run_debug_simulation(
    spot_df,                # NIFTY 50 index candles (signal detection)
    ce_df,                  # CE option candles (pricing)
    pe_df,                  # PE option candles (pricing)
    ce_name:    str = "",
    pe_name:    str = "",
    alert_threshold: int   = 1,
    min_accuracy:    float = 30.0,
    max_hold_bars:   int   = 30,
    sl_multiplier:   float = 1.2,
    target_rr:       float = 3.0,
):
    """
    Full debug simulation: runs the strategy engine bar-by-bar on historical
    candles and returns TWO outputs:
      1. signal_log   — every bar's decision with full reasoning (for the debug table)
      2. trades       — completed trades (for P&L summary)

    This lets you test the entire alert pipeline without live market hours:
    see exactly which bar fired a signal, which gate blocked it, and why.
    """
    if spot_df is None or spot_df.empty or len(spot_df) < 30:
        return [], []

    import numpy as _np

    # Build timestamp-indexed price lookups for CE and PE
    _ce_map: dict = {}
    _pe_map: dict = {}
    if ce_df is not None and not ce_df.empty:
        for _ts, _row in ce_df.iterrows():
            _ce_map[_ts] = {"open": float(_row.get("open", _row.get("close", 0))),
                            "close": float(_row.get("close", 0)),
                            "high":  float(_row.get("high",  0)),
                            "low":   float(_row.get("low",   0))}
    if pe_df is not None and not pe_df.empty:
        for _ts, _row in pe_df.iterrows():
            _pe_map[_ts] = {"open": float(_row.get("open", _row.get("close", 0))),
                            "close": float(_row.get("close", 0)),
                            "high":  float(_row.get("high",  0)),
                            "low":   float(_row.get("low",   0))}

    def _nb(price_map, ts):
        if not price_map: return None
        if ts in price_map: return price_map[ts]
        prior = [t for t in sorted(price_map) if t <= ts]
        return price_map[prior[-1]] if prior else None

    # Pre-compute indicators on index candles
    data = spot_df.copy()
    data["EMA9"]    = data["close"].ewm(span=9,  adjust=False).mean()
    data["EMA21"]   = data["close"].ewm(span=21, adjust=False).mean()
    data["SMA20"]   = data["close"].rolling(20).mean()
    data["ATR"]     = calculate_atr(data, 14)
    data["ADX"]     = calculate_adx(data, 14)
    data["MACD"]    = data["close"].ewm(span=12).mean() - data["close"].ewm(span=26).mean()
    data["Sig"]     = data["MACD"].ewm(span=9).mean()
    data["VoluSMA"] = data["volume"].rolling(10).mean().shift(1)
    _delta = data["close"].diff()
    _gain  = (_delta.where(_delta > 0, 0)).rolling(14).mean()
    _loss  = (-_delta.where(_delta < 0, 0)).rolling(14).mean()
    data["RSI"] = 100 - (100 / (1 + _gain / (_loss + 1e-10)))

    signal_log = []   # full decision log — every bar
    trades     = []   # completed trades only
    active     = None
    pending    = None
    _cooldown_until = {}   # contract → bar_index when cooldown ends
    COOLDOWN_BARS = 10     # bars to stay out after a trade closes

    for i in range(30, len(data)):
        row    = data.iloc[i]
        prev   = data.iloc[i-1]
        bar_ts = data.index[i]
        spot   = float(row["close"])
        atr    = float(row["ATR"]) if row["ATR"] == row["ATR"] else 1.0
        adx    = float(row["ADX"]) if row["ADX"] == row["ADX"] else 15.0
        t_str  = bar_ts.strftime("%d-%b %H:%M") if hasattr(bar_ts, "strftime") else str(bar_ts)
        vol_r  = (float(row["volume"]) / float(row["VoluSMA"])
                  if row["VoluSMA"] and row["VoluSMA"] > 0 else 0)

        ce_bar = _nb(_ce_map, bar_ts)
        pe_bar = _nb(_pe_map, bar_ts)
        ce_ltp = round(ce_bar["close"], 2) if ce_bar else 0
        pe_ltp = round(pe_bar["close"], 2) if pe_bar else 0

        entry_record = {
            "Time":       t_str,
            "NIFTY":      round(spot, 2),
            "ADX":        round(adx, 1),
            "Vol×":       round(vol_r, 2),
            "CE ₹":       ce_ltp if ce_ltp else None,   # None instead of "—" — Arrow-compatible
            "PE ₹":       pe_ltp if pe_ltp else None,
            "Strategy":   "",
            "Side":       "",
            "Outcome":    "💤 Monitoring",
            "Gate":       "",
            "Entry ₹":    None,   # numeric cols must be None, not str "—"
            "SL ₹":       None,
            "TGT ₹":      None,
        }

        # ── Exit active trade ──────────────────────────────────────────────
        if active is not None:
            side    = active["side"]
            opt_bar = _nb(_ce_map if side == "CE" else _pe_map, bar_ts)
            if opt_bar:
                ch = opt_bar["high"]; cl = opt_bar["low"]
                if ch >= active["Target"]:
                    active["Exit"] = active["Target"]; active["Exit Reason"] = "🎯 TARGET"
                    active["Exit_Time"] = t_str; active["Status"] = "WIN"
                    active["Profit %"] = f"+{(active['Target']/active['Entry']-1)*100:.1f}%"
                    trades.append(active.copy())
                    _cooldown_until[active["Contract"]] = i + COOLDOWN_BARS
                    active = None
                elif cl <= active["Stop Loss"]:
                    active["Exit"] = active["Stop Loss"]; active["Exit Reason"] = "🛑 SL HIT"
                    active["Exit_Time"] = t_str; active["Status"] = "LOSS"
                    active["Profit %"] = f"-{(1-active['Stop Loss']/active['Entry'])*100:.1f}%"
                    trades.append(active.copy())
                    _cooldown_until[active["Contract"]] = i + COOLDOWN_BARS
                    active = None
                else:
                    active["Bars"] += 1
                    if active["Bars"] >= max_hold_bars:
                        active["Exit"] = opt_bar["close"]; active["Exit Reason"] = "⏰ TIME"
                        active["Exit_Time"] = t_str
                        active["Status"] = "WIN" if opt_bar["close"] > active["Entry"] else "LOSS"
                        active["Profit %"] = f"{(opt_bar['close']/active['Entry']-1)*100:+.1f}%"
                        trades.append(active.copy())
                        _cooldown_until[active["Contract"]] = i + COOLDOWN_BARS
                        active = None

        # ── Execute pending entry ──────────────────────────────────────────
        if pending is not None and active is None and i == pending["entry_bar"]:
            side    = pending["side"]
            opt_bar = _nb(_ce_map if side == "CE" else _pe_map, bar_ts)
            contract = ce_name if side == "CE" else pe_name
            if opt_bar and opt_bar["open"] > 0:
                ep = opt_bar["open"]
                sl = max(ep * 0.50, ep - atr * sl_multiplier)
                tg = ep + atr * sl_multiplier * target_rr
                active = {
                    "Contract": contract, "side": side,
                    "Strategy": pending["strategy"], "Signal": pending["signal"],
                    "Entry_Time": t_str, "Exit_Time": None,
                    "Entry": round(ep, 2), "Exit": None,
                    "Stop Loss": round(sl, 2), "Target": round(tg, 2),
                    "Status": "OPEN", "Exit Reason": None, "Bars": 0,
                }
            pending = None

        if active is not None:
            entry_record["Outcome"] = "🔄 IN TRADE"
            entry_record["Gate"]    = f"Bars={active.get('Bars',0)} | Entry=₹{active.get('Entry','?')}"
            signal_log.append(entry_record)
            continue
        if pending is not None:
            entry_record["Outcome"] = "⏳ ENTRY PENDING"
            signal_log.append(entry_record)
            continue

        # ── Signal detection (same 4 strategies as hybrid backtest) ──────
        side = strat = sig_label = None

        # FO_Sniper
        ema_bull = float(prev["EMA9"]) > float(prev["EMA21"]) and float(row["EMA9"]) > float(row["EMA21"])
        macd_bull = float(row["MACD"]) > float(row["Sig"]) and float(prev["MACD"]) <= float(prev["Sig"])
        ema_bear  = float(prev["EMA9"]) < float(prev["EMA21"]) and float(row["EMA9"]) < float(row["EMA21"])
        macd_bear = float(row["MACD"]) < float(row["Sig"]) and float(prev["MACD"]) >= float(prev["Sig"])
        if ema_bull and macd_bull and adx >= 18:
            side, strat, sig_label = "CE", "FO_Sniper", "EMA×+MACD×"
        elif ema_bear and macd_bear and adx >= 18:
            side, strat, sig_label = "PE", "FO_Sniper", "EMA×+MACD×"

        # Vol_Explosion
        if side is None and vol_r >= 2.5 and i >= 5:
            roc5 = (float(row["close"]) / float(data.iloc[i-5]["close"]) - 1) * 100
            if roc5 > 0.3:
                side, strat, sig_label = "CE", "Vol_Explosion", f"Vol{vol_r:.1f}× +{roc5:.2f}%"
            elif roc5 < -0.3:
                side, strat, sig_label = "PE", "Vol_Explosion", f"Vol{vol_r:.1f}× {roc5:.2f}%"

        # Momentum_Burst
        if side is None and i >= 5:
            roc5 = (float(row["close"]) / float(data.iloc[i-5]["close"]) - 1) * 100
            if roc5 > 0.5:
                side, strat, sig_label = "CE", "Momentum_Burst", f"+{roc5:.2f}%/5bars"
            elif roc5 < -0.5:
                side, strat, sig_label = "PE", "Momentum_Burst", f"{roc5:.2f}%/5bars"

        # Mkt_Structure: 5 consecutive HH+HL or LL+LH (MATCHES run_hybrid_backtest)
        # Was 4 bars → fired more signals → zombie trades → blocked real signals.
        if side is None and i >= 10:
            highs = [float(data.iloc[j]["high"]) for j in range(i-4, i+1)]
            lows  = [float(data.iloc[j]["low"])  for j in range(i-4, i+1)]
            if all(highs[k] > highs[k-1] for k in range(1, 5)) and all(lows[k] > lows[k-1] for k in range(1, 5)):
                side, strat, sig_label = "CE", "Mkt_Structure", "HH+HL×5"
            elif all(highs[k] < highs[k-1] for k in range(1, 5)) and all(lows[k] < lows[k-1] for k in range(1, 5)):
                side, strat, sig_label = "PE", "Mkt_Structure", "LL+LH×5"

        if side is None:
            signal_log.append(entry_record)
            continue

        # Signal detected — run gates
        contract  = ce_name if side == "CE" else pe_name
        ltp       = ce_ltp  if side == "CE" else pe_ltp
        entry_record["Strategy"] = strat
        entry_record["Side"]     = side

        # Gate: cooldown (simulator only — backtester has NO cooldown, that's why they differ)
        if _cooldown_until.get(contract, 0) > i:
            remaining = _cooldown_until[contract] - i
            entry_record["Strategy"] = strat or ""
            entry_record["Side"]     = side or ""
            entry_record["Outcome"]  = f"❄️ COOLDOWN ({remaining} bars)"
            entry_record["Gate"]     = "Same contract traded recently — blocked by simulator cooldown"
            signal_log.append(entry_record)
            continue

        # Gate: no option price
        if ltp <= 0:
            entry_record["Outcome"] = "🚫 NO PRICE"
            entry_record["Gate"]    = "Option LTP = 0 (no candle data)"
            signal_log.append(entry_record)
            continue

        # Gate: threshold (simulate alert_threshold check on index strategies)
        # For simulation we always pass at 1+ signal per the run parameters
        # (already filtered by the strategy engine above)

        # Gate: SL sanity — auto-correct rather than block
        sl_dist = atr * sl_multiplier
        sl      = max(ltp * 0.50, ltp - sl_dist)
        tgt     = ltp + sl_dist * target_rr
        sl_note = ""
        if sl >= ltp:
            sl = round(ltp * 0.50, 2)
            sl_note = " (SL corrected)"

        # Signal PASSES all gates — queue entry
        pending = {
            "entry_bar": i + 1,
            "side":      side,
            "strategy":  strat,
            "signal":    sig_label,
            "atr":       atr,
            "adx":       adx,
            "vol_ratio": vol_r,
            "spot":      spot,
        }
        entry_record["Outcome"]  = f"✅ REGISTERED{sl_note}"
        entry_record["Gate"]     = "—"
        entry_record["Entry ₹"]  = round(ltp, 2)
        entry_record["SL ₹"]     = round(sl, 2)
        entry_record["TGT ₹"]    = round(tgt, 2)
        signal_log.append(entry_record)

    return signal_log, trades


def run_options_backtest(df, symbol_name, max_hold_bars=30, sl_multiplier=1.2,
                          target_rr=3.0, opposite_df=None):
    """
    Premium Options Backtester - complete entry/exit flow with P&L tracking.
    """
    if df.empty or len(df) < 30:
        return []
    data = df.copy()

    # Pre-calculate indicators
    data['EMA_9'] = data['close'].ewm(span=9, adjust=False).mean()
    data['EMA_21'] = data['close'].ewm(span=21, adjust=False).mean()
    data['Vol_SMA'] = data['volume'].rolling(window=10).mean().shift(1)
    data['ATR'] = calculate_atr(data, 14)
    data['ADX'] = calculate_adx(data, 14)
    data['MACD'] = data['close'].ewm(span=12).mean() - data['close'].ewm(span=26).mean()
    data['Signal_Line'] = data['MACD'].ewm(span=9).mean()
    data['SMA20'] = data['close'].rolling(20).mean()
    data['BB_Std'] = data['close'].rolling(20).std()
    data['BB_Upper'] = data['SMA20'] + (2 * data['BB_Std'])
    data['KC_Upper'] = data['SMA20'] + (1.5 * data['ATR'])
    data['Squeeze'] = data['BB_Upper'] < data['KC_Upper']

    # ── Load NIFTY 50 spot data for Trend Energy ────────────────────────────
    # calculate_trend_energy() is designed for index/spot data, NOT option data.
    # Options have erratic price movement → ADX always < 12 → Trend Energy ~32.
    # Fix: load the NIFTY 50 5m DataFrame once and pass a spot window per bar.
    _spot_df_te = None
    try:
        import api_helper as _api_te
        _spot_df_te = _api_te.get_data_from_db("NIFTY 50", "5m")
        if _spot_df_te is not None and _spot_df_te.empty:
            _spot_df_te = None
    except Exception:
        _spot_df_te = None

    closed_trades = []
    active_trade = None


    # pending_entry: signal detected on candle i, will enter on candle i+1 OPEN
    pending_entry = None

    for i in range(30, len(data)):
        curr = data.iloc[i]
        prev = data.iloc[i-1]
        prev2 = data.iloc[i-2] if i >= 2 else None

        # ── EXECUTE PENDING ENTRY (enter at OPEN of candle AFTER signal) ───────
        # This prevents same-candle entry+exit (the "0 bars" bug).
        # Real trading: you can't enter at the close of a signal candle; you get
        # filled at the open of the NEXT candle.
        # opp_window_cur: align opposite DF to current bar for double-gate
        opp_window_cur = None
        if opposite_df is not None:
            try:
                ts_i = data.index[i]
                opp_window_cur = opposite_df[opposite_df.index <= ts_i].tail(30)
                if len(opp_window_cur) < 14:
                    opp_window_cur = None
            except Exception:
                pass
        if pending_entry is not None and active_trade is None:
            pe_strategy, pe_signal, pe_context, pe_atr, pe_adx, pe_vol_ratio, pe_bar = pending_entry
            if i == pe_bar:   # this is the bar AFTER the signal
                entry_p = curr['open']   # fill at open of next candle
                symbol_upper = symbol_name.upper() if isinstance(symbol_name, str) else ""
                if symbol_upper.endswith("CE"):
                    contract_type = "CE"
                elif symbol_upper.endswith("PE"):
                    contract_type = "PE"
                else:
                    contract_type = "CE" if any(x in pe_signal.upper() for x in ["UP","BUY","BULL"]) else "PE"

                # ── DOUBLE-GATE: Re-run TACE at entry candle (bar i+1) ─────────
                # Gap between signal (bar i) and entry (bar i+1) can cause BS/Conf
                # to shift. Row 2 example: BS=70 at signal → BS=60 at entry.
                # Enforce gates AGAIN with the latest data to prevent stale passes.
                try:
                    from market_intelligence import run_tace, calculate_net_edge
                    entry_window = data.iloc[max(0, i - 29): i + 1]
                    tace_re = run_tace(entry_window, option_type=contract_type)
                    if not tace_re.get("approved", True):
                        pending_entry = None   # Conditions changed — CANCEL entry
                        continue               # Skip to next candle
                    # Net Edge re-check with updated data if opposite available
                    if opp_window_cur is not None and len(opp_window_cur) >= 14:
                        ne_re = calculate_net_edge(entry_window, opp_window_cur, contract_type)
                        if not ne_re.get("trade_allowed", True):
                            pending_entry = None
                            continue
                except Exception:
                    pass   # fail-open — never cancel a trade due to a code error

                # ── Spot Confirmation Filter ───────────────────────────────────
                # BUG FIX: The strict "close > open" check blocked the BEST signals
                # (BS=90, Conf=80) when NIFTY had a momentarily bearish entry candle
                # (02-Jun 10:25: BS=90 blocked because NIFTY close was 0.05% below open).
                # That trade was a missed winner.
                #
                # Updated rule: only cancel entry if NIFTY drops > 0.15% on entry candle.
                # Small bearish candles (-0.15% to 0%) are noise, not reversal signals.
                # Strong bearish candles (< -0.15%) are genuine counter-trend signals → block.
                try:
                    import api_helper as _api
                    _spot_df = _api.get_data_from_db("NIFTY 50", "5m")
                    if _spot_df is not None and not _spot_df.empty:
                        _entry_ts = data.index[i]
                        _spot_bar = _spot_df[_spot_df.index == _entry_ts]
                        if not _spot_bar.empty:
                            _s_close = float(_spot_bar['close'].iloc[0])
                            _s_open  = float(_spot_bar['open'].iloc[0])
                            _s_pct   = (_s_close - _s_open) / _s_open * 100 if _s_open > 0 else 0
                            # CE: cancel only if NIFTY drops more than 0.15% on entry candle
                            if contract_type == "CE" and _s_pct < -0.15:
                                pending_entry = None
                                continue
                            # PE: cancel only if NIFTY rises more than 0.15% on entry candle
                            elif contract_type == "PE" and _s_pct > 0.15:
                                pending_entry = None
                                continue
                except Exception:
                    pass   # fail-open — spot data unavailable is OK

                active_trade = Trade(
                    entry_time=data.index[i],
                    entry_price=entry_p,
                    strategy=pe_strategy,
                    signal_type=pe_signal,
                    atr=pe_atr,
                    adx=pe_adx,
                    volume_ratio=pe_vol_ratio,
                    entry_pattern=pe_context,
                    entry_bar_index=i,
                    contract_type=contract_type,
                    symbol=symbol_name,
                )
                sl_dist = pe_atr * sl_multiplier
                # Cap SL at 8% of entry for options (prevents 15% phantom SL trades)
                max_sl_dist = entry_p * 0.08
                sl_dist = min(sl_dist, max_sl_dist)
                if contract_type == "CE":
                    active_trade.stop_loss = entry_p - sl_dist
                    active_trade.target    = entry_p + (sl_dist * target_rr)
                else:  # PE — buy when PE price is rising (market falling)
                    active_trade.stop_loss = entry_p - sl_dist
                    active_trade.target    = entry_p + (sl_dist * target_rr)

                # ── Capture entry conditions (Module 5+6) + Trade DNA ─────────
                entry_window = data.iloc[max(0, i - 30): i + 1]
                try:
                    from market_intelligence import (capture_market_snapshot,
                                                     calculate_trade_confidence,
                                                     calculate_trend_strength)
                    entry_snap = capture_market_snapshot(entry_window, live_price=entry_p,
                                                        label=f"{contract_type} entry")

                    # Module 5: Trend Strength at entry
                    ts_res = calculate_trend_strength(entry_window)
                    bull_sc = ts_res.get("bull_score", 50)

                    # Module 6: Trade Confidence at entry — shows WHICH factors drove entry
                    cf_res     = calculate_trade_confidence(entry_window, option_type=contract_type)
                    conf_sc    = cf_res.get("confidence", 50)
                    conf_tier  = cf_res.get("tier", "Unknown")
                    factors    = cf_res.get("factors", {})

                    # Human-readable entry conditions: "Trend✅(20) OI✅(20) Delta✅(20) Gamma❌(0) Breadth⚠(15)"
                    cond_parts = []
                    for fname, fdata in factors.items():
                        pts  = fdata.get("points", 0)
                        ok   = fdata.get("pass", False)
                        icon = "✅" if ok else ("⚠" if pts >= 10 else "❌")
                        cond_parts.append(f"{fname}{icon}({pts})")
                    cond_summary = (f"BullScore={bull_sc} | Conf={conf_sc}/100 [{conf_tier}] | "
                                    f"{' | '.join(cond_parts)} | ADX={pe_adx:.1f} Vol={pe_vol_ratio:.1f}x")

                    active_trade.entry_snapshot           = entry_snap
                    active_trade.entry_bull_score         = bull_sc
                    active_trade.entry_confidence         = conf_sc
                    active_trade.entry_confidence_tier    = conf_tier
                    active_trade.entry_conditions_summary = cond_summary
                    active_trade.entry_vol_ratio          = pe_vol_ratio
                    active_trade.entry_factors            = factors

                except Exception:
                    # Minimal fallback so TMIS can still run
                    active_trade.entry_snapshot = {
                        "price": entry_p, "adx": pe_adx, "vol_ratio": pe_vol_ratio,
                        "oi_activity": "Unknown", "oi_score": 50,
                        "above_vwap": True, "price_vs_ema9_pct": 0.1,
                        "ema9": entry_p * 0.99, "timestamp": str(data.index[i])
                    }
                    active_trade.entry_conditions_summary = (
                        f"ADX={pe_adx:.1f} | Vol={pe_vol_ratio:.1f}x | {pe_signal}"
                    )
                pending_entry = None

        # ── DETECT SIGNAL (queue entry for NEXT candle) ───────────────────────
        if active_trade is None and pending_entry is None:
            # Align opposite data to current timestamp for bidirectional validation
            opp_window = None
            if opposite_df is not None:
                try:
                    ts_cur     = data.index[i]
                    opp_window = opposite_df[opposite_df.index <= ts_cur].tail(30)
                    if len(opp_window) < 14:
                        opp_window = None
                except Exception:
                    pass

            entry_signal = _check_entry_signals(curr, prev, prev2, data, i,
                                                 symbol_name=symbol_name,
                                                 opposite_df=opp_window,
                                                 spot_df=_spot_df_te)
            if entry_signal is not None:
                strategy_name, signal_text, context = entry_signal
                atr_val = curr['ATR'] if not pd.isna(curr['ATR']) else 0
                adx_val = curr['ADX'] if not pd.isna(curr['ADX']) else 0
                vol_r   = (curr['volume'] / curr['Vol_SMA']) if curr['Vol_SMA'] > 0 else 1.0
                if i + 1 < len(data):
                    pending_entry = (strategy_name, signal_text, context,
                                     atr_val, adx_val, vol_r, i + 1)

        # ── EXIT LOGIC ────────────────────────────────────────────────────────
        if active_trade is not None:
            bars_held = i - active_trade.entry_bar_index

            # Guard: never exit on the same candle as entry (bars_held==0).
            if bars_held >= 1:
                tpe_exit = False

                # ── Priority 0: Trailing SL (above entry) wins over everything ─────
                # BUG FIX (Row 6): SL was trailed to 640.88 (above entry 639.00).
                # TPE ran survival=34 and exited at curr_close=632.70 (BELOW locked SL).
                # This converted a guaranteed WIN (exit at 640.88) into a LOSS (-0.99%).
                # Fix: if trailing SL > entry AND curr_low <= SL → SL fires first.
                if (active_trade.stop_loss > active_trade.entry_price and
                        float(curr['low']) <= active_trade.stop_loss):
                    _gain_pct = (active_trade.stop_loss - active_trade.entry_price) / active_trade.entry_price * 100
                    active_trade.close_trade(
                        data.index[i], active_trade.stop_loss,
                        f"\U0001f3f9 TRAILING SL (locked +{_gain_pct:.1f}%)",
                        bars_held
                    )
                    closed_trades.append(active_trade)
                    active_trade = None
                    tpe_exit = True   # skip all remaining checks this bar

                # ── TRADE PROTECTION ENGINE (TPE) — only if not already exited ────
                # Priority 0 may have set tpe_exit=True and active_trade=None above.
                # Only run the TPE survival engine if the trade is still open.
                if not tpe_exit and active_trade is not None:
                    entry_snap = getattr(active_trade, 'entry_snapshot', {})
                    curr_price = float(curr['close'])
                    ep         = active_trade.entry_price

                try:
                    from market_intelligence import (calculate_alert_health,
                                                     calculate_trend_energy,
                                                     calculate_confidence_drift,
                                                     evaluate_trade_survival)
                    ctx_df = data.iloc[max(0, i - 30): i + 1]

                    # --- Health score (Module 8) ---
                    h_score, n_failing, n_factors = 80, 0, 0
                    if entry_snap:
                        health_res = calculate_alert_health(
                            entry_snap, ctx_df,
                            trade_type="BUY", live_price=curr_price
                        )
                        h_score   = health_res.get("health", 80)
                        n_failing = len(health_res.get("degraded", []))
                        n_factors = len(health_res.get("factors", {}))

                    # --- Trend Energy (Module 11) ---
                    te_res   = calculate_trend_energy(ctx_df)
                    te_score = te_res.get("energy", 50)

                    # --- Gamma proxy (ADX — already in scope, no import needed) ---
                    try:
                        adx_s    = calculate_adx(ctx_df, 14)
                        gamma_px = min(100, float(adx_s.iloc[-1]) * 2.5)
                    except Exception:
                        gamma_px = 50

                    # --- ATR for trailing stop calculation ---
                    atr_s = ctx_df["close"].diff().abs().rolling(14).mean()
                    atr_v = float(atr_s.iloc[-1]) if not atr_s.empty else 0

                    # --- AngelOne F&O Charges (charges-aware break-even SL) ---
                    try:
                        from market_intelligence import calculate_fo_charges
                        _ch = calculate_fo_charges(ep, curr_price)
                        _charges_per_unit = _ch.get("per_unit", 0.0)
                    except Exception:
                        _charges_per_unit = ep * 0.0055   # fallback ~0.55%

                    # --- Run Trade Protection Engine ---
                    tpe = evaluate_trade_survival(
                        entry_price      = ep,
                        current_price    = curr_price,
                        health_score     = h_score if n_factors >= 4 else 70,
                        reversal_prob    = max(0, 100 - h_score),
                        confidence       = h_score if n_factors >= 4 else 70,
                        trend_energy     = te_score,
                        gamma_score      = int(gamma_px),
                        atr              = atr_v,
                        bars_held        = bars_held,
                        charges_per_unit = _charges_per_unit,   # CHARGES FIX
                    )

                    survival    = tpe["survival_score"]
                    tpe_action  = tpe["action"]
                    tpe_pnl_pct = tpe["pnl_pct"]

                    # ── Trailing SL: update stop_loss in-place ─────────────────
                    if tpe["should_trail"] and tpe["new_sl"] is not None:
                        new_sl_proposed = tpe["new_sl"]
                        # Only RAISE the SL, never lower it (ratchet mechanism)
                        if new_sl_proposed > active_trade.stop_loss:
                            active_trade.stop_loss = round(new_sl_proposed, 2)

                    # ── Hard Exit rules ────────────────────────────────────────
                    #  EXIT_PROFIT: price > entry AND survival dropping → exit in green
                    #  EXIT_EVEN  : price near entry AND health critical → break-even exit
                    #  EXIT_LOSS  : price below entry AND survival critical → cut early
                    if tpe["should_exit"] and (n_factors >= 4 or bars_held >= 5):
                        pnl_tag = (
                            "PROFIT LOCKED" if tpe["in_profit"] else
                            "BREAK-EVEN"    if tpe["near_entry"] else
                            "CUT EARLY"
                        )
                        active_trade.close_trade(
                            data.index[i], curr_price,
                            f"\U0001f6e1\ufe0f TPE {pnl_tag} | "
                            f"survival {survival:.0f}/100 | {tpe_action} | "
                            f"P&L {tpe_pnl_pct:+.1f}%",
                            bars_held
                        )
                        closed_trades.append(active_trade)
                        active_trade = None
                        tpe_exit = True

                except Exception:
                    pass  # fail-open — let SL handle it

                if not tpe_exit and active_trade is not None:
                    if curr['low'] <= active_trade.stop_loss:
                        active_trade.close_trade(data.index[i], active_trade.stop_loss,
                                                 "\U0001f6d1 STOP LOSS", bars_held)
                        closed_trades.append(active_trade)
                        active_trade = None
                    elif curr['high'] >= active_trade.target:
                        active_trade.close_trade(data.index[i], active_trade.target,
                                                 "\U0001f3af TARGET HIT", bars_held)
                        active_trade = None
                    elif bars_held >= max_hold_bars:
                        active_trade.close_trade(data.index[i], curr['close'],
                                                 f"\u23f1\ufe0f TIME STOP ({max_hold_bars} bars)", bars_held)
                        closed_trades.append(active_trade)
                        active_trade = None

    return [trade.to_dict() for trade in closed_trades]


def _check_entry_signals(curr, prev, prev2, data, current_idx,
                          symbol_name="", opposite_df=None, spot_df=None):
    """
    TRADE ADMISSION CONTROL ENGINE (TACE)
    ======================================
    Hard gate. ALL checks must pass before any strategy signal is evaluated.
    Based on backtest analysis: blocking Bull<70 OR Conf<70 alone eliminates
    76% of bad trades, improves win rate 36%→50%, avg P&L +0.33%→+5.37%.

    TACE Gates (from reviewer analysis of 25-trade backtest):
      Gate 1 — BullScore >= 70         (Module 5 Trend Strength)
      Gate 2 — Confidence >= 70        (Module 6 Trade Confidence)
      Gate 3 — Trend Energy >= 60      (Module 11 Sideways Killer)
      Gate 4 — Directional Conviction  (Trend+OI not both zero)
      Gate 5 — Bidirectional Validation (PE Threat net check)

    Safeguards (time/context based):
      SF-1 — Market Stabilization (09:15-09:30 hard block)
      SF-2 — Post-Spike Cooldown (3 bars after vol≥4x AND price≥12%)
      SF-3 — End-of-Day Tightening (after 14:15 both Trend+OI must be >0)
    """
    # ─────────────────────────────────────────────────────────────────────────
    # PRE-COMPUTE all intelligence in ONE block (modules called once each bar)
    # Default values are fail-open so the system never silently blocks all trades.
    # ─────────────────────────────────────────────────────────────────────────
    bull_sc    = 50    # Module 5
    conf_sc    = 50    # Module 6
    energy     = 50    # Module 11
    t_pts      = 10    # Factor: Trend (VWAP)
    o_pts      = 10    # Factor: OI activity
    ct         = "PE" if "PE" in str(symbol_name).upper() else "CE"
    window     = data.iloc[max(0, current_idx - 29): current_idx + 1]

    try:
        from market_intelligence import (calculate_trend_strength,
                                          calculate_trade_confidence,
                                          calculate_trend_energy)
        ts_res  = calculate_trend_strength(window)
        cf_res  = calculate_trade_confidence(window, option_type=ct)
        # Use NIFTY 50 spot data for Trend Energy — option price ADX is
        # always low (erratic movement) giving a structural score of ~32.
        # The energy function is designed for index data, not option prices.
        if spot_df is not None and not spot_df.empty:
            try:
                _ts_cur = data.index[current_idx]
                _spot_window = spot_df[spot_df.index <= _ts_cur].tail(30)
                te_res = calculate_trend_energy(_spot_window) if len(_spot_window) >= 22 else calculate_trend_energy(window)
            except Exception:
                te_res = calculate_trend_energy(window)
        else:
            te_res  = calculate_trend_energy(window)

        bull_sc  = ts_res.get("bull_score", 50)
        conf_sc  = cf_res.get("confidence", 50)
        energy   = te_res.get("energy", 50)
        facts    = cf_res.get("factors", {})
        t_pts    = facts.get("Trend", {}).get("points", 10)
        o_pts    = facts.get("OI",    {}).get("points", 10)
    except Exception:
        pass  # fail-open: defaults already set above

    # ─────────────────────────────────────────────────────────────────────────
    # TACE GATE 1 — BullScore < 70 → REJECT
    # Root cause: Row 9 (BullScore=24, LOSS), Row 22 (BullScore=55, LOSS), etc.
    # ─────────────────────────────────────────────────────────────────────────
    if bull_sc < 70:
        return None

    # ─────────────────────────────────────────────────────────────────────────
    # TACE GATE 2 — Confidence < 70 → REJECT
    # Root cause: trades with [Avoid] and [Medium] tier still entering.
    # Confidence < 70 means only 3.5/5 factors pass — not enough conviction.
    # Previous threshold was 50 (blocks [Avoid]); raising to 70 blocks [Medium]
    # for weak setups as well.
    # ─────────────────────────────────────────────────────────────────────────
    if conf_sc < 70:
        return None

    # ─────────────────────────────────────────────────────────────────────────
    # TACE GATE 3 — Trend Energy < 60 → REJECT (raised from 35)
    # Market must be actually trending, not just "not fully sideways".
    # ─────────────────────────────────────────────────────────────────────────
    if energy < 60:
        return None

    # ─────────────────────────────────────────────────────────────────────────
    # TACE GATE 4 — Directional Conviction (both Trend+OI zero → reject)
    # Even with Bull≥70 and Conf≥70, if both VWAP and OI signal are 0, there
    # is no directional thesis in the option itself.
    # ─────────────────────────────────────────────────────────────────────────
    if t_pts == 0 and o_pts == 0:
        return None

    # ─────────────────────────────────────────────────────────────────────────
    # TACE GATE 5 — Bidirectional Validation (opposite side threat check)
    # If PE is being aggressively bought while entering CE (or vice versa),
    # conflicting market positioning → reject.
    # ─────────────────────────────────────────────────────────────────────────
    # ─────────────────────────────────────────────────────────────────────────
    # TACE GATE 5 — Net Edge (CE Strength − PE Threat) >= 20
    # TACE GATE 6 — Battlefield Advantage (Bull Army − Bear Army) >= 15
    #
    # Reviewer note: "Bull Army=74 Bear Army=68 is not a strong trade.
    # The battlefield is balanced. if advantage < 15: reject_trade()"
    # ─────────────────────────────────────────────────────────────────────────
    if opposite_df is not None:
        try:
            from market_intelligence import calculate_net_edge
            ts_cur     = data.index[current_idx]
            opp_window = opposite_df[opposite_df.index <= ts_cur].tail(30)
            if len(opp_window) >= 14:
                ne = calculate_net_edge(window, opp_window, trade_type=ct)

                # Gate 5: Net Edge must be >= 20
                if not ne.get("trade_allowed", True):
                    return None   # Net Edge < 20 — PE side too strong

                # Gate 6: Battlefield advantage must be decisive (>= 15)
                # Bull Army − Bear Army < 15 means balanced battlefield — no clear edge
                advantage = ne.get("advantage", 100)
                if advantage < 15:
                    return None   # Battlefield balanced — no decisive edge to trade
        except Exception:
            pass  # fail-open — network/data issue, allow trade

    # ─────────────────────────────────────────────────────────────────────────
    # SAFEGUARD SF-1 — Market Stabilization (time-of-day)
    # 09:15-09:30: hard block (overnight gap digestion)
    # 09:30-09:45: only if energy≥70 AND conf≥85 (A+ setup)
    # ─────────────────────────────────────────────────────────────────────────
    try:
        ts_bar = data.index[current_idx]
        bar_h  = getattr(ts_bar, 'hour',   -1)
        bar_m  = getattr(ts_bar, 'minute', -1)
        if bar_h >= 0:
            bar_min = bar_h * 60 + bar_m
            if bar_min < 9*60+30:
                return None   # 09:15-09:30: hard block
            if bar_min < 9*60+45:
                if energy < 70 or conf_sc < 85:
                    return None   # 09:30-09:45: A+ only
    except Exception:
        pass

    # ─────────────────────────────────────────────────────────────────────────
    # SAFEGUARD SF-2 — Post-Spike Cooldown
    # ROOT CAUSE FIX: Row 1 (02-Jun 10:25) was entered after a signal that fired
    # ON a spike candle (10:20: vol=1.9x, H-L=14.8%). Old filter required vol≥4x
    # (never triggered on 1.9x) and checked CLOSE-OPEN instead of H-L range.
    #
    # Fixes:
    #   1. CURRENT-CANDLE check: if the signal candle ITSELF is a spike, don't enter
    #   2. Lower vol threshold: 1.5x (not 4x) — 2x average is already unusual
    #   3. Use H-L range (not close-open): captures intraday volatility properly
    # ─────────────────────────────────────────────────────────────────────────
    try:
        vol_avg_now = float(data['volume'].iloc[max(0, current_idx-11):current_idx].mean()) or 1

        # Check 1: Current candle is itself a spike (signal fired at top of spike)
        curr_vol_r  = float(curr['volume']) / vol_avg_now
        curr_hl_pct = (float(curr['high']) - float(curr['low'])) / (float(curr['low']) or 1) * 100
        curr_co_pct = abs(float(curr['close']) - float(curr['open'])) / (float(curr['open']) or 1) * 100
        if curr_vol_r >= 1.5 and (curr_hl_pct >= 10.0 or curr_co_pct >= 8.0):
            return None   # Entering at top of spike candle — extremely risky

        # Check 2: Previous 1-3 candles had a spike (cooldown window)
        for lookback in (1, 2, 3):
            if current_idx >= lookback:
                pc         = data.iloc[current_idx - lookback]
                pc_hl_pct  = (float(pc['high']) - float(pc['low'])) / (float(pc['low']) or 1) * 100
                va_base    = max(current_idx - 11 - lookback, 0)
                vol_avg_lb = float(data['volume'].iloc[va_base:current_idx - lookback + 1].mean()) or 1
                pc_vol_r   = float(pc['volume']) / vol_avg_lb
                # Lowered thresholds: 1.5x vol AND 10% H-L range
                if pc_vol_r >= 1.5 and pc_hl_pct >= 10.0:
                    return None   # Recent spike — cooldown period active
    except Exception:
        pass

    # ─────────────────────────────────────────────────────────────────────────
    # SAFEGUARD SF-3 — End-of-Day Tightening
    # After 14:15 IST: both Trend AND OI must score > 0.
    # ─────────────────────────────────────────────────────────────────────────
    try:
        ts_bar = data.index[current_idx]
        bar_h  = getattr(ts_bar, 'hour',   -1)
        bar_m  = getattr(ts_bar, 'minute', -1)
        if bar_h >= 0 and (bar_h * 60 + bar_m) >= (14 * 60 + 15):
            if t_pts < 10 or o_pts < 10:
                return None
    except Exception:
        pass

    # ─────────────────────────────────────────────────────────────────────────
    # ALL TACE GATES PASSED — now check strategy signals
    # ─────────────────────────────────────────────────────────────────────────

    if prev2 is not None:
        try:
            if data['Squeeze'].iloc[current_idx-2] and not data['Squeeze'].iloc[current_idx-1] and not curr['Squeeze']:
                if curr['close'] > curr['SMA20']:
                    return ("Vol_Squeeze", "🌋 SQUEEZE BREAKOUT UP", f"SMA={curr['SMA20']:.2f}")
        except Exception:
            pass

    try:
        if curr['Vol_SMA'] > 0:
            vol_ratio = curr['volume'] / curr['Vol_SMA']
            if vol_ratio >= 1.5 and prev['close'] <= prev['EMA_9'] and curr['close'] > curr['EMA_9']:
                return ("FO_Sniper", "🚀 F&O SNIPER", f"VolRatio={vol_ratio:.2f}")
    except Exception:
        pass

    try:
        if curr['ADX'] > 25 and prev['MACD'] <= prev['Signal_Line'] and curr['MACD'] > curr['Signal_Line']:
            return ("Momentum_Rider", "🔥 MACD CROSSOVER", f"ADX={curr['ADX']:.1f}")
    except Exception:
        pass

    try:
        if curr['ADX'] > 25 and prev['EMA_9'] <= prev['EMA_21'] and curr['EMA_9'] > curr['EMA_21']:
            return ("EMA_Trend", "📈 GOLDEN CROSS", f"ADX={curr['ADX']:.1f}")
    except Exception:
        pass

    return None

# ══════════════════════════════════════════════════════════════════════════════
# VOLUME EXPLOSION STRATEGY (Strategy 12)
# Fires on the FIRST candle of an options explosion — no lag, no EMA wait.
# Key fix for the June 2/5 scenario where 3-20x volume surges were missed.
# ══════════════════════════════════════════════════════════════════════════════

def apply_volume_explosion(df, vol_threshold: float = 2.5, price_threshold: float = 5.0):
    # vol_threshold: lowered to 2.5× (was 3×) — options have spikey volume patterns
    # price_threshold: lowered to 5% (was 8%) — options move fast on expiry day
    """
    Fires IMMEDIATELY when a single candle shows:
      - Volume ≥ vol_threshold × 10-period average  (default 3.5x)
      - Absolute price change ≥ price_threshold %   (default 8%)
    
    This is the signal that catches the very first candle of an options breakout.
    The standard EMA crossover only fires on the SECOND candle, by which time
    the move is already 30–50% done.
    """
    if df is None or len(df) < 12:
        return {"signal": "NO_DATA", "action": "WAIT", "vol_ratio": 0, "pct_chg": 0}

    data    = df.copy()
    curr_v  = float(data["volume"].iloc[-1])
    avg_v   = float(data["volume"].rolling(10).mean().shift(1).iloc[-1] or 1)
    vol_r   = curr_v / avg_v if avg_v > 0 else 1.0

    curr_c  = float(data["close"].iloc[-1])
    prev_c  = float(data["close"].iloc[-2])
    pct_chg = (curr_c - prev_c) / prev_c * 100 if prev_c > 0 else 0

    # ATR for stop placement
    atr_s  = calculate_atr(data, 14)
    atr    = float(atr_s.iloc[-1]) if not atr_s.empty else abs(curr_c - prev_c)

    if vol_r >= vol_threshold and abs(pct_chg) >= price_threshold:
        direction = "BUY" if pct_chg > 0 else "SELL"
        sl_dist   = round(atr * 1.5, 2)
        entry     = curr_c
        sl        = round(entry - sl_dist, 2) if direction == "BUY" else round(entry + sl_dist, 2)
        target    = round(entry + sl_dist * 4, 2) if direction == "BUY" else round(entry - sl_dist * 4, 2)

        return {
            "signal": f"🔥 VOLUME EXPLOSION: {direction} | {vol_r:.1f}x vol, {pct_chg:+.1f}%",
            "action": direction,
            "entry":  entry,
            "sl":     sl,
            "target": target,
            "vol_ratio":  round(vol_r, 2),
            "pct_chg":    round(pct_chg, 2),
            "atr":        round(atr, 2),
            "tsl_trigger": round(entry + atr, 2) if direction == "BUY" else round(entry - atr, 2),
            "tsl_trail":  round(atr * 0.7, 2),
        }

    # Near-explosion WATCH (vol 2.5x+, price 5%+)
    if vol_r >= 2.5 and abs(pct_chg) >= 5.0:
        direction = "BUY" if pct_chg > 0 else "SELL"
        return {
            "signal": f"⚠ Vol build-up {vol_r:.1f}x, {pct_chg:+.1f}% — watch for explosion",
            "action": "WAIT",  # Watch only
            "vol_ratio": round(vol_r, 2), "pct_chg": round(pct_chg, 2),
        }

    return {
        "signal": f"Vol {vol_r:.1f}x avg, {pct_chg:+.1f}% — no explosion",
        "action": "WAIT",
        "vol_ratio": round(vol_r, 2), "pct_chg": round(pct_chg, 2),
    }


# ══════════════════════════════════════════════════════════════════════════════
# MOMENTUM BURST STRATEGY (Strategy 13)
# Detects sustained multi-candle directional moves with increasing volume.
# ══════════════════════════════════════════════════════════════════════════════

def apply_momentum_burst(df, lookback: int = 5, min_move_pct: float = 8.0,
    # min_move_pct: lowered 15→8% — options need lower threshold than index candles
                          min_vol_ratio: float = 1.5):
    """
    Fires when:
      - Price has moved > min_move_pct % over the last `lookback` candles
      - Volume in the last 3 candles is > min_vol_ratio × preceding average
      - The move is in ONE direction (≥70% of candles are same-directional)
    
    This catches the June 5 scenario: PE rose from 92 to 140 (+52%) over 9 candles.
    The strategy would fire after 3–4 candles when the trend is confirmed.
    """
    if df is None or len(df) < lookback + 5:
        return {"signal": "NO_DATA", "action": "WAIT"}

    window      = df.tail(lookback).copy()
    start_price = float(window["close"].iloc[0])
    end_price   = float(window["close"].iloc[-1])
    total_move  = (end_price - start_price) / start_price * 100 if start_price > 0 else 0

    # Direction consistency: count up/down candles
    candle_dirs = (window["close"].diff().dropna() > 0)
    up_pct      = candle_dirs.sum() / len(candle_dirs) * 100

    # Volume trending up
    recent_vol  = float(df["volume"].tail(3).mean())
    base_vol    = float(df["volume"].iloc[-(lookback+5):-(lookback)].mean() or 1)
    vol_r       = recent_vol / base_vol if base_vol > 0 else 1.0

    atr_s = calculate_atr(df, 14)
    atr   = float(atr_s.iloc[-1]) if not atr_s.empty else abs(end_price - start_price) / lookback
    curr  = end_price

    is_burst_up   = total_move >= min_move_pct  and up_pct >= 65 and vol_r >= min_vol_ratio
    is_burst_down = total_move <= -min_move_pct and up_pct <= 35 and vol_r >= min_vol_ratio

    if is_burst_up:
        sl_dist = round(atr * 1.5, 2)
        return {
            "signal":  f"🚀 MOMENTUM BURST BUY | +{total_move:.1f}% over {lookback} candles, vol {vol_r:.1f}x",
            "action":  "BUY",
            "entry":   curr,
            "sl":      round(curr - sl_dist, 2),
            "target":  round(curr + sl_dist * 3, 2),
            "total_move": round(total_move, 2),
            "vol_ratio":  round(vol_r, 2),
            "atr":        round(atr, 2),
            "tsl_trigger": round(curr + atr, 2),
            "tsl_trail":  round(atr * 0.8, 2),
        }

    if is_burst_down:
        sl_dist = round(atr * 1.5, 2)
        return {
            "signal":  f"🔻 MOMENTUM BURST SELL | {total_move:.1f}% over {lookback} candles, vol {vol_r:.1f}x",
            "action":  "SELL",
            "entry":   curr,
            "sl":      round(curr + sl_dist, 2),
            "target":  round(curr - sl_dist * 3, 2),
            "total_move": round(total_move, 2),
            "vol_ratio":  round(vol_r, 2),
            "atr":        round(atr, 2),
        }

    return {
        "signal": f"Momentum {total_move:+.1f}% / {lookback} bars, vol {vol_r:.1f}x — not triggered",
        "action": "WAIT",
        "total_move": round(total_move, 2), "vol_ratio": round(vol_r, 2),
    }
