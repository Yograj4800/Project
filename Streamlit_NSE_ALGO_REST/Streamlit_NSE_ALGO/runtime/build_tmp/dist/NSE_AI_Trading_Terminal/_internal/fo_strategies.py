import numpy as np
import pandas as pd

def get_fo_presets():
    """
    Returns standard F&O structural templates for the architecture.
    """
    return {
        "Custom Build": [],
        "Short Straddle (Non-Directional)": [
            {"type": "CE", "action": "SELL", "strike_offset": 0, "premium": 150, "qty": 50},
            {"type": "PE", "action": "SELL", "strike_offset": 0, "premium": 130, "qty": 50}
        ],
        "Long Strangle (High Volatility)": [
            {"type": "CE", "action": "BUY", "strike_offset": 100, "premium": 80, "qty": 50},
            {"type": "PE", "action": "BUY", "strike_offset": -100, "premium": 70, "qty": 50}
        ],
        "Bull Call Spread (Mild Bullish)": [
            {"type": "CE", "action": "BUY", "strike_offset": 0, "premium": 150, "qty": 50},
            {"type": "CE", "action": "SELL", "strike_offset": 200, "premium": 60, "qty": 50}
        ],
        "Iron Condor (Defined Risk Range)": [
            {"type": "CE", "action": "SELL", "strike_offset": 100, "premium": 90, "qty": 50},
            {"type": "CE", "action": "BUY", "strike_offset": 200, "premium": 40, "qty": 50},
            {"type": "PE", "action": "SELL", "strike_offset": -100, "premium": 80, "qty": 50},
            {"type": "PE", "action": "BUY", "strike_offset": -200, "premium": 35, "qty": 50}
        ]
    }

def analyze_fo_payoff(spot_price, active_legs):
    """
    Advanced mathematical modeling engine for complex F&O positions.
    Calculates exact PnL vectors, break-evens, and maximum risk/reward limits.
    """
    if not active_legs:
        return np.array([spot_price]), np.array([0.0]), 0.0, 0.0, []

    # Expiry price simulation range (+/- 12% around current spot price)
    price_range = np.linspace(spot_price * 0.88, spot_price * 1.12, 120)
    combined_payoff = np.zeros_like(price_range)
    
    total_net_premium = 0.0

    for leg in active_legs:
        strike = float(leg['strike'])
        premium = float(leg['premium'])
        qty = int(leg['qty'])
        
        # Calculate Option Intrinsic Value at Expiry
        if leg['type'] == 'CE':
            intrinsic = np.maximum(price_range - strike, 0.0)
        else: # PE
            intrinsic = np.maximum(strike - price_range, 0.0)
            
        # PnL accounting based on Long (Buy) or Short (Sell) execution
        if leg['action'] == 'BUY':
            leg_pnl = (intrinsic - premium) * qty
            total_net_premium -= premium * qty
        else: # SELL
            leg_pnl = (premium - intrinsic) * qty
            total_net_premium += premium * qty
            
        combined_payoff += leg_pnl

    max_profit = float(np.max(combined_payoff))
    max_loss = float(np.min(combined_payoff))
    
    # Finding mathematical break-even points (where PnL crosses zero)
    break_evens = []
    for i in range(len(price_range) - 1):
        if (combined_payoff[i] * combined_payoff[i+1] <= 0):
            # Linear interpolation for precise break-even calculation
            p1, p2 = price_range[i], price_range[i+1]
            v1, v2 = combined_payoff[i], combined_payoff[i+1]
            if v2 != v1:
                exact_be = p1 - v1 * (p2 - p1) / (v2 - v1)
                break_evens.append(round(exact_be, 2))

    return price_range, combined_payoff, round(max_profit, 2), round(max_loss, 2), break_evens