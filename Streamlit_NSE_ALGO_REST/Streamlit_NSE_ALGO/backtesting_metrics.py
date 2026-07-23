"""
backtesting_metrics.py - Trade tracking and performance metrics
"""
import pandas as pd
import numpy as np
from datetime import datetime
from typing import List, Dict, Tuple, Optional


class Trade:
    """Represents a single trade with full entry/exit metadata."""

    def __init__(
        self,
        entry_time,
        entry_price: float,
        strategy: str,
        signal_type: str,
        atr: float,
        adx: float,
        volume_ratio: float = 1.0,
        entry_pattern: str = "",
        entry_bar_index: int = 0,
        contract_type: str = "CE",
        symbol: str = "",
    ):
        self.entry_time     = entry_time
        self.entry_price    = float(entry_price)
        self.strategy       = strategy
        self.signal_type    = signal_type
        self.entry_atr      = float(atr)
        self.entry_adx      = float(adx)
        self.volume_ratio   = float(volume_ratio)
        self.entry_pattern  = entry_pattern
        self.entry_bar_index = int(entry_bar_index)
        self.contract_type  = str(contract_type).upper()  # CE or PE
        self.symbol         = str(symbol)

        # Set on entry (from run_options_backtest)
        self.stop_loss: float = 0.0
        self.target:    float = 0.0
        self.entry_snapshot: dict = {}   # Trade DNA snapshot for TMIS health monitoring

        # Entry market conditions — set in run_options_backtest after capture_market_snapshot
        self.entry_bull_score:         int   = 0
        self.entry_confidence:         int   = 0
        self.entry_confidence_tier:    str   = ""
        self.entry_conditions_summary: str   = ""   # e.g. "Trend✅ OI✅ Delta✅ Gamma⚠ Breadth❌"
        self.entry_vol_ratio:          float = 1.0
        self.entry_factors:            dict  = {}   # raw factor scores from Module 6

        # Set on close
        self.exit_time   = None
        self.exit_price  = None
        self.exit_reason = None
        self.profit      = None
        self.profit_pct  = None
        self.bars_held   = None
        self.status      = None  # WIN | LOSS | BREAKEVEN

    def close_trade(self, exit_time, exit_price: float, exit_reason: str, bars_held: int):
        self.exit_time   = exit_time
        self.exit_price  = float(exit_price)
        self.exit_reason = exit_reason
        self.bars_held   = int(bars_held)

        self.profit     = self.exit_price - self.entry_price
        self.profit_pct = (self.profit / self.entry_price) * 100 if self.entry_price else 0.0

        if self.profit > 0:
            self.status = "WIN"
        elif self.profit < 0:
            self.status = "LOSS"
        else:
            self.status = "BREAKEVEN"

        # ── Exit reason clarification ──────────────────────────────────────────
        # The TPE trailing ratchet moves SL above entry and above target as price rises.
        # When that raised SL is hit, the raw label is still "STOP LOSS" even though:
        #   a) exit_price > entry_price  → actually a locked profit (trailing SL)
        #   b) exit_price > target       → the trade ran BEYOND its original target
        # Fix both cases so the export is truthful.
        if "STOP LOSS" in str(exit_reason):
            gain_pct = self.profit_pct
            if self.exit_price > self.entry_price:
                if self.target and self.exit_price > self.target:
                    over_tgt = (self.exit_price - self.target) / self.target * 100
                    self.exit_reason = (
                        f"\U0001f680 RUNNER EXIT (target beaten +{over_tgt:.1f}%, "
                        f"locked +{gain_pct:.1f}%)"
                    )
                else:
                    self.exit_reason = f"\U0001f3f9 TRAILING SL (locked +{gain_pct:.1f}%)"

        # FIX misleading "BREAK-EVEN" label when exit is actually below entry
        # Rows 6 & 7 showed "TPE BREAK-EVEN" with -0.99% / -0.76% — those are LOSSES.
        # The TPE was doing the right thing (limiting loss vs full SL), but the label
        # was wrong. Rename to "PROTECTED EXIT" with actual P&L and amount saved vs SL.
        if "BREAK-EVEN" in str(self.exit_reason):
            if self.exit_price < self.entry_price:
                # It's a small controlled loss, not break-even
                loss_pct = abs(self.profit_pct)
                sl_dist  = abs(self.entry_price - self.stop_loss) / self.entry_price * 100 if self.stop_loss else 0
                saved    = sl_dist - loss_pct if sl_dist > 0 else 0
                self.exit_reason = self.exit_reason.replace(
                    "BREAK-EVEN",
                    f"PROTECTED EXIT ({loss_pct:.2f}% loss"
                    + (f", saved {saved:.1f}% vs SL" if saved > 0.1 else "") + ")"
                )
            elif self.exit_price > self.entry_price:
                self.exit_reason = self.exit_reason.replace("BREAK-EVEN", "BREAK-EVEN+")


    def _fmt_time(self, t):
        if t is None:
            return "-"
        if isinstance(t, datetime):
            return t.strftime("%d-%b %H:%M")
        return str(t)

    def to_dict(self) -> Dict:
        """Convert trade to a flat dict for Streamlit DataFrames."""
        contract = self.symbol if self.symbol else ""
        if self.symbol:
            sym_upper = self.symbol.upper()
            if not (sym_upper.endswith("CE") or sym_upper.endswith("PE")) and self.contract_type:
                contract = f"{self.symbol} {self.contract_type}"
        elif self.contract_type:
            contract = self.contract_type

        return {
            "Contract":    contract,
            "Entry_Time":  self._fmt_time(self.entry_time),
            "Exit_Time":   self._fmt_time(self.exit_time),
            "Strategy":    self.strategy,
            "Signal":      self.signal_type,
            "Entry":       self.entry_price,
            "Stop Loss":   self.stop_loss,
            "Target":      self.target,
            "Exit":        self.exit_price if self.exit_price is not None else 0.0,
            "Profit (₹)":  round(self.profit, 2) if self.profit is not None else 0.0,
            "Profit %":    f"{self.profit_pct:.2f}%" if self.profit_pct is not None else "-",
            "Status":      self.status or "-",
            "Bars":        self.bars_held or 0,
            "Exit Reason": self.exit_reason or "-",
            "Entry ADX":   round(self.entry_adx, 2),
            # ── Entry conditions (new) ──────────────────────────────────────────
            "Entry BullScore": self.entry_bull_score,
            "Entry Conf":      self.entry_confidence,
            "Conf Tier":       self.entry_confidence_tier,
            "Vol@Entry":       round(self.entry_vol_ratio, 2),
            "Entry Conditions": self.entry_conditions_summary,
            # ── TACE status ─────────────────────────────────────────────────────
            "TACE": ("✅ Approved"
                     if self.entry_bull_score >= 70 and self.entry_confidence >= 70
                     else f"⚠ Weak BS={self.entry_bull_score} Conf={self.entry_confidence}"),
            # Shows how much loss the TPE prevented vs waiting for the full SL
            "TPE Saved %": (
                round(
                    abs(self.entry_price - self.stop_loss) / self.entry_price * 100
                    - abs(self.profit_pct or 0), 2
                )
                if self.stop_loss and self.profit_pct and self.profit_pct < 0
                   and "TPE" in str(self.exit_reason) or "TRAIL" in str(self.exit_reason)
                   or "PROTECTED" in str(self.exit_reason)
                else 0.0
            ),
            # Keep raw exit time for live-alert recency check in dashboard
            "raw_time":    self.exit_time,
        }


class BacktestMetrics:
    """Comprehensive trading statistics over a list of closed trades."""

    def __init__(self, trades: List[Trade]):
        # Accept both Trade objects and dicts (from to_dict())
        self.trades      = [t for t in trades if isinstance(t, Trade) and t.status is not None]
        self.total_trades = len(self.trades)

    # ── helpers ───────────────────────────────────────────────────────────────

    @property
    def winning_trades(self) -> List[Trade]:
        return [t for t in self.trades if t.status == "WIN"]

    @property
    def losing_trades(self) -> List[Trade]:
        return [t for t in self.trades if t.status == "LOSS"]

    # ── core metrics ──────────────────────────────────────────────────────────

    @property
    def win_rate(self) -> float:
        if self.total_trades == 0:
            return 0.0
        return (len(self.winning_trades) / self.total_trades) * 100

    @property
    def loss_rate(self) -> float:
        return 100.0 - self.win_rate

    @property
    def total_profit(self) -> float:
        return sum(t.profit for t in self.trades if t.profit is not None)

    @property
    def avg_profit_per_trade(self) -> float:
        if self.total_trades == 0:
            return 0.0
        return self.total_profit / self.total_trades

    @property
    def avg_win(self) -> float:
        if not self.winning_trades:
            return 0.0
        return sum(t.profit for t in self.winning_trades) / len(self.winning_trades)

    @property
    def avg_loss(self) -> float:
        if not self.losing_trades:
            return 0.0
        return abs(sum(t.profit for t in self.losing_trades) / len(self.losing_trades))

    @property
    def profit_factor(self) -> float:
        gross_win  = sum(t.profit for t in self.winning_trades if t.profit and t.profit > 0)
        gross_loss = abs(sum(t.profit for t in self.losing_trades if t.profit and t.profit < 0))
        if gross_loss == 0:
            return float("inf") if gross_win > 0 else 0.0
        return gross_win / gross_loss

    @property
    def max_drawdown(self) -> Tuple[float, int]:
        if not self.trades:
            return 0.0, 0
        cumulative = np.cumsum([t.profit if t.profit else 0 for t in self.trades])
        running_max = np.maximum.accumulate(cumulative)
        drawdown    = cumulative - running_max
        max_dd      = abs(float(np.min(drawdown)))
        max_dd_idx  = int(np.argmin(drawdown))
        return max_dd, max_dd_idx

    @property
    def recovery_factor(self) -> float:
        max_dd, _ = self.max_drawdown
        if max_dd == 0:
            return float("inf") if self.total_profit > 0 else 0.0
        return self.total_profit / max_dd

    @property
    def avg_bars_held(self) -> float:
        if self.total_trades == 0:
            return 0.0
        total = sum(t.bars_held for t in self.trades if t.bars_held)
        return total / self.total_trades

    @property
    def expectancy(self) -> float:
        return self.avg_profit_per_trade

    @property
    def consecutive_wins(self) -> int:
        streak = 0
        for trade in reversed(self.trades):
            if trade.status == "WIN":
                streak += 1
            else:
                break
        return streak

    @property
    def consecutive_losses(self) -> int:
        streak = 0
        for trade in reversed(self.trades):
            if trade.status == "LOSS":
                streak += 1
            else:
                break
        return streak

    # ── breakdowns ────────────────────────────────────────────────────────────

    def strategy_breakdown(self) -> Dict[str, Dict]:
        breakdown: Dict[str, Dict] = {}
        for trade in self.trades:
            s = trade.strategy
            if s not in breakdown:
                breakdown[s] = {"total": 0, "wins": 0, "losses": 0, "profit": 0.0}
            breakdown[s]["total"] += 1
            if trade.status == "WIN":
                breakdown[s]["wins"] += 1
            elif trade.status == "LOSS":
                breakdown[s]["losses"] += 1
            breakdown[s]["profit"] += trade.profit if trade.profit else 0

        for s, data in breakdown.items():
            data["win_rate"] = (data["wins"] / data["total"] * 100) if data["total"] > 0 else 0.0
            data["avg_trade"] = data["profit"] / data["total"] if data["total"] > 0 else 0.0
        return breakdown

    def get_summary(self) -> Dict:
        max_dd, _ = self.max_drawdown
        return {
            "Total Trades":        self.total_trades,
            "Winning Trades":      len(self.winning_trades),
            "Losing Trades":       len(self.losing_trades),
            "Win Rate":            f"{self.win_rate:.2f}%",
            "Loss Rate":           f"{self.loss_rate:.2f}%",
            "Avg Win":             f"₹{self.avg_win:.2f}",
            "Avg Loss":            f"₹{self.avg_loss:.2f}",
            "Avg Profit/Trade":    f"₹{self.avg_profit_per_trade:.2f}",
            "Total Profit":        f"₹{self.total_profit:.2f}",
            "Profit Factor":       f"{self.profit_factor:.2f}",
            "Max Drawdown":        f"₹{max_dd:.2f}",
            "Recovery Factor":     f"{self.recovery_factor:.2f}",
            "Avg Bars Held":       f"{self.avg_bars_held:.0f}",
            "Expectancy":          f"₹{self.expectancy:.2f}",
            "Longest Win Streak":  self.consecutive_wins,
            "Longest Loss Streak": self.consecutive_losses,
            "Strategy Breakdown":  self.strategy_breakdown(),
        }
