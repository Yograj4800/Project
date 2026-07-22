"""
notifications.py — 3-Layer Notification System for HFT Pro Terminal
═══════════════════════════════════════════════════════════════════════════════
Layer 1  In-App Alerts       (Streamlit session state — already running)
Layer 2  Telegram            (Bot API — instant mobile notifications)
Layer 3  Voice               (Windows TTS via pyttsx3)

Architecture:
  Guardian Bot / Live Alert
        ↓
  NotificationManager.send(event)
        ↓ (parallel)
  [Layer 1] App notification queue
  [Layer 2] Telegram Bot API
  [Layer 3] pyttsx3 TTS engine

Every Guardian Bot owns a Telegram thread_id so replies stay threaded
under the original entry message — creating a live trading diary per trade.
"""

import os
import threading
import queue
import time
import json
from datetime import datetime
from dataclasses import dataclass, field
from typing import Optional, List
from enum import Enum


# ── Notification Levels ─────────────────────────────────────────────────────

class NLevel(str, Enum):
    INFO     = "INFO"     # Entry alert, healthy trade
    WARNING  = "WARNING"  # Health drop, PE threat, thesis weakening
    CRITICAL = "CRITICAL" # Exit recommended, reversal imminent
    SILENT   = "SILENT"   # Internal only, no push


# ── Event dataclass ─────────────────────────────────────────────────────────

@dataclass
class NotificationEvent:
    level:       NLevel
    title:       str
    body:        str
    contract:    str    = ""
    entry_price: float  = 0.0
    live_price:  float  = 0.0
    bull_score:  int    = 0
    confidence:  int    = 0
    health:      int    = 0
    survival:    float  = 0.0
    pe_threat:   int    = 0
    action:      str    = ""
    pnl_pct:     float  = 0.0     # P&L % — shown in exit and trail messages
    pnl_inr:     float  = 0.0     # P&L ₹ (1 lot) — shown in exit messages
    sl_trailed:  bool   = False    # True = SL trail notification
    new_sl:      float  = 0.0     # New SL value after trailing
    timestamp:   datetime = field(default_factory=datetime.now)
    # Telegram thread tracking
    thread_msg_id: Optional[int] = None  # reply to this message_id for threading


# ── Telegram helper ─────────────────────────────────────────────────────────

def _tg_send(token: str, chat_id: str, text: str,
              reply_to: Optional[int] = None,
              parse_mode: str = "HTML") -> Optional[int]:
    """
    Send a Telegram message. Returns the message_id on success.
    Silent on failure — never crashes the guardian.
    """
    if not token or not chat_id:
        return None
    try:
        import urllib.request, urllib.parse
        payload = {"chat_id": chat_id, "text": text, "parse_mode": parse_mode}
        if reply_to:
            payload["reply_to_message_id"] = reply_to
        data = urllib.parse.urlencode(payload).encode()
        req  = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage", data=data
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            result = json.loads(resp.read())
            if result.get("ok"):
                return result["result"]["message_id"]
    except Exception:
        pass
    return None


# ── TTS helper ───────────────────────────────────────────────────────────────

def _speak(text: str):
    """Windows TTS via pyttsx3. Silent if unavailable."""
    try:
        import pyttsx3
        engine = pyttsx3.init()
        engine.setProperty("rate", 155)
        engine.say(text)
        engine.runAndWait()
        engine.stop()
    except Exception:
        pass   # pyttsx3 not installed or no audio device


# ── Message templates ────────────────────────────────────────────────────────

def _format_telegram(event: NotificationEvent) -> str:
    """Format a rich Telegram HTML message for each event type."""
    ts   = event.timestamp.strftime("%H:%M:%S")
    inst = event.contract[-14:] if event.contract else "Unknown"

    # Helper: compute live P&L if not already provided
    _pct = event.pnl_pct
    _inr = event.pnl_inr
    if _pct == 0 and event.entry_price > 0 and event.live_price > 0:
        _pct = (event.live_price - event.entry_price) / event.entry_price * 100
        _inr = (event.live_price - event.entry_price) * 75   # 1 lot
    _pct_sign = "🟢" if _pct >= 0 else "🔴"
    _pct_str  = f"{_pct:+.2f}%"
    _inr_str  = f"₹{_inr:+,.0f}"

    if event.level == NLevel.INFO:
        # ── Trade Entry message ───────────────────────────────────────────
        return (
            f"🚀 <b>NEW ALERT — {inst}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Entry Price: <b>₹{event.entry_price:.2f}</b>\n"
            f"Bull Score:  <b>{event.bull_score}/100</b>\n"
            f"Confidence:  <b>{event.confidence}/100</b>\n"
            f"Health:      <b>{event.health}/100</b>\n"
            f"Survival:    <b>{event.survival:.0f}/100</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🕐 {ts}  |  Guardian started ✅"
        )

    elif event.sl_trailed:
        # ── SL Trail notification (new SL locked) ─────────────────────────
        return (
            f"🔒 <b>SL TRAILED — {inst}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Entry:       <b>₹{event.entry_price:.2f}</b>\n"
            f"Current:     <b>₹{event.live_price:.2f}</b>\n"
            f"New SL:      <b>₹{event.new_sl:.2f}</b> (locked)\n"
            f"P&L:         {_pct_sign} <b>{_pct_str}</b>  ({_inr_str})\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🕐 {ts}  |  Profit protected 🛡️"
        )

    elif event.level == NLevel.WARNING:
        # ── Trade monitoring / health warning ─────────────────────────────
        return (
            f"⚠️ <b>TRADE ALERT — {inst}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Entry:     <b>₹{event.entry_price:.2f}</b>\n"
            f"Current:   <b>₹{event.live_price:.2f}</b>\n"
            f"P&L:       {_pct_sign} <b>{_pct_str}</b>  ({_inr_str})\n"
            f"Health:    <b>{event.health}/100</b>\n"
            f"Survival:  <b>{event.survival:.0f}/100</b>\n"
            f"Action:    <b>{event.action}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🕐 {ts}"
        )

    elif event.level == NLevel.CRITICAL and "EXIT" in event.action:
        # ── Trade Exit message with full P&L breakdown ─────────────────────
        _exit_emoji = "✅" if _pct >= 0 else "❌"
        _lot_cap = event.entry_price * 75  # capital used (1 lot)
        return (
            f"{_exit_emoji} <b>TRADE EXITED — {inst}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Exit Reason: <b>{event.body[:60]}</b>\n"
            f"Entry:       <b>₹{event.entry_price:.2f}</b>\n"
            f"Exit:        <b>₹{event.live_price:.2f}</b>\n"
            f"P&L:         {_pct_sign} <b>{_pct_str}  ({_inr_str})</b>\n"
            f"Capital:     <b>₹{_lot_cap:,.0f}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🕐 {ts}  |  Guardian stopped"
        )

    elif event.level == NLevel.CRITICAL:
        # ── Other critical alerts ─────────────────────────────────────────
        return (
            f"⛔ <b>CRITICAL — {inst}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<b>{event.title}</b>\n"
            f"{event.body}\n"
            f"Entry:     <b>₹{event.entry_price:.2f}</b>\n"
            f"Current:   <b>₹{event.live_price:.2f}</b>\n"
            f"P&L:       {_pct_sign} <b>{_pct_str}  ({_inr_str})</b>\n"
            f"Survival:  <b>{event.survival:.0f}/100</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🕐 {ts}"
        )

    else:
        return f"<b>{event.title}</b>\n{event.body}\n🕐 {ts}"


def _format_voice(event: NotificationEvent) -> str:
    """Short spoken text for TTS."""
    inst = event.contract.replace("NIFTY","Nifty ").replace("JUN26","").replace("CE"," CE").replace("PE"," PE")
    if not inst.strip() or "NIFTY 50" in event.contract:
        return ""   # Don't speak index watch alerts
    if event.level == NLevel.INFO:
        return (f"New trade alert. {inst}. "
                f"Entry at {event.entry_price:.0f} rupees. "
                f"Confidence {event.confidence} percent.")
    elif event.sl_trailed:
        return (f"Stop loss trailed. {inst}. "
                f"Profit protected. New stop at {event.new_sl:.0f}.")
    elif event.level == NLevel.WARNING:
        return (f"Warning. {inst}. "
                f"Trade health dropped to {event.health}. "
                f"Suggested action: {event.action.replace('_',' ').lower()}.")
    elif event.level == NLevel.CRITICAL:
        return (f"CRITICAL. {inst}. "
                f"{event.title}. "
                f"Survival {event.survival:.0f}. "
                f"Action: {event.action.replace('_',' ').lower()} immediately.")
    return f"{event.title}. {inst}."


# ── Notification Manager ─────────────────────────────────────────────────────

class NotificationManager:
    """
    Central hub for all 3 notification layers.
    Thread-safe. Runs a background worker thread to avoid blocking the guardian.

    Telegram threading:
    ─────────────────────────────────────────────────────
    When a trade opens, the entry message is sent and its message_id stored.
    All subsequent alerts for the same contract reply to that message_id,
    creating a live thread-per-trade in Telegram.

    Usage:
        nm = NotificationManager(tg_token="...", tg_chat_id="...", tts_enabled=True)
        nm.notify_entry(contract, entry_price, bull_score, confidence, health, pe_threat)
        nm.notify_health_drop(contract, health_now, health_prev, action, reason)
        nm.notify_exit(contract, action, reason, live_price, entry_price)
    """

    def __init__(self,
                 tg_token:    str  = "",
                 tg_chat_id:  str  = "",
                 tts_enabled: bool = False,
                 min_level:   NLevel = NLevel.INFO):
        self.tg_token   = tg_token
        self.tg_chat_id = tg_chat_id
        self.tts_on     = tts_enabled
        self.min_level  = min_level

        # Per-contract Telegram thread root message IDs
        self._thread_ids: dict = {}          # contract → Telegram message_id
        self._thread_lock = threading.Lock()

        # Background sender queue (non-blocking notifications)
        self._queue:  queue.Queue = queue.Queue(maxsize=500)
        self._worker = threading.Thread(target=self._send_loop,
                                        daemon=True, name="Notify-Worker")
        self._worker.start()

        # Level 1 in-app queue (read by Streamlit on next render)
        self.app_events: List[NotificationEvent] = []
        self._app_lock = threading.Lock()

    # ── Public helpers ───────────────────────────────────────────────────────

    def notify_entry(self, contract: str, entry_price: float,
                      bull_score: int, confidence: int,
                      health: int, pe_threat: int, survival: float = 80.0):
        ev = NotificationEvent(
            level=NLevel.INFO, title=f"NEW ALERT — {contract[-10:]}",
            body=f"Entered at ₹{entry_price:.2f}",
            contract=contract, entry_price=entry_price,
            bull_score=bull_score, confidence=confidence,
            health=health, pe_threat=pe_threat, survival=survival,
            action="ENTRY"
        )
        self._dispatch(ev)

    def notify_health_drop(self, contract: str, health_now: int, health_prev: int,
                            action: str, reason: str, survival: float,
                            pe_threat: int = 0, live_price: float = 0, entry_price: float = 0):
        drop = health_prev - health_now
        ev = NotificationEvent(
            level=NLevel.WARNING if action not in ("EXIT_PROFIT","EXIT_EVEN","EXIT_LOSS") else NLevel.CRITICAL,
            title=f"HEALTH DROPPED {health_prev}→{health_now} (-{drop})",
            body=reason[:200],
            contract=contract, entry_price=entry_price, live_price=live_price,
            health=health_now, survival=survival, pe_threat=pe_threat, action=action
        )
        self._dispatch(ev)

    def notify_pe_surge(self, contract: str, pe_threat: int, prev_threat: int,
                         survival: float, live_price: float = 0, entry_price: float = 0):
        ev = NotificationEvent(
            level=NLevel.WARNING,
            title=f"PE THREAT SURGE {prev_threat}→{pe_threat}",
            body=f"Opposite side building. Net edge narrowing.",
            contract=contract, entry_price=entry_price, live_price=live_price,
            pe_threat=pe_threat, survival=survival, action="MONITOR"
        )
        self._dispatch(ev)

    def notify_exit(self, contract: str, action: str, reason: str,
                     live_price: float, entry_price: float, survival: float,
                     pnl_pct: float = 0.0, pnl_inr: float = 0.0):
        if pnl_pct == 0 and entry_price > 0 and live_price > 0:
            pnl_pct = (live_price - entry_price) / entry_price * 100
            pnl_inr = (live_price - entry_price) * 75
        ev = NotificationEvent(
            level=NLevel.CRITICAL,
            title=f"EXIT — {action}",
            body=reason[:200],
            contract=contract, entry_price=entry_price, live_price=live_price,
            survival=survival, action=action,
            pnl_pct=round(pnl_pct, 2), pnl_inr=round(pnl_inr, 2)
        )
        self._dispatch(ev)

    def notify_sl_trail(self, contract: str, entry_price: float,
                         live_price: float, new_sl: float, survival: float = 50):
        """Send notification when SL is trailed to protect profit."""
        pnl_pct = (live_price - entry_price) / entry_price * 100 if entry_price > 0 else 0
        pnl_inr = (live_price - entry_price) * 75 if entry_price > 0 else 0
        ev = NotificationEvent(
            level=NLevel.WARNING,
            title=f"SL TRAIL — {contract[-14:]}",
            body=f"SL moved to ₹{new_sl:.2f} to protect profit",
            contract=contract, entry_price=entry_price, live_price=live_price,
            survival=survival, action="SL_TRAIL",
            pnl_pct=round(pnl_pct, 2), pnl_inr=round(pnl_inr, 2),
            sl_trailed=True, new_sl=new_sl
        )
        self._dispatch(ev)

    def notify_thesis_broken(self, contract: str, integrity_pct: int,
                               failed_factors: list, live_price: float = 0, entry_price: float = 0):
        failed_str = ", ".join(failed_factors[:4])
        ev = NotificationEvent(
            level=NLevel.CRITICAL,
            title=f"THESIS BROKEN — {integrity_pct}% intact",
            body=f"Failed factors: {failed_str}. Original trade logic invalid.",
            contract=contract, entry_price=entry_price, live_price=live_price,
            action="EXIT_THESIS"
        )
        self._dispatch(ev)

    def drain_app_events(self) -> List[NotificationEvent]:
        """Called by dashboard on every render to get level-1 events."""
        with self._app_lock:
            events = list(self.app_events)
            self.app_events = []
        return events

    # ── Internal dispatch ────────────────────────────────────────────────────

    def _dispatch(self, ev: NotificationEvent):
        """Put event in the background send queue."""
        if ev.level.value < self.min_level.value:
            return
        try:
            self._queue.put_nowait(ev)
        except queue.Full:
            pass

    def _send_loop(self):
        """Background thread: drains the queue and sends to all layers."""
        while True:
            try:
                ev: NotificationEvent = self._queue.get(timeout=2)
            except queue.Empty:
                continue
            try:
                self._send_app(ev)
                self._send_telegram(ev)
                # Voice fires for ALL levels (INFO = entry, WARNING, CRITICAL = exit)
                # Previously only WARNING+CRITICAL — missed trade entry announcements
                self._send_voice(ev)
            except Exception:
                pass

    def _send_app(self, ev: NotificationEvent):
        """Layer 1: store in the app event list for Streamlit to display."""
        with self._app_lock:
            self.app_events.append(ev)
            if len(self.app_events) > 100:
                self.app_events = self.app_events[-100:]

    def _send_telegram(self, ev: NotificationEvent):
        """Layer 2: send to Telegram, reply to thread if trade already started."""
        if not self.tg_token or not self.tg_chat_id:
            return
        text = _format_telegram(ev)
        with self._thread_lock:
            root_id = self._thread_ids.get(ev.contract)

        msg_id = _tg_send(self.tg_token, self.tg_chat_id, text,
                           reply_to=root_id)
        # Store root message_id for this trade (first message = entry)
        if msg_id and ev.action == "ENTRY":
            with self._thread_lock:
                self._thread_ids[ev.contract] = msg_id

    def _send_voice(self, ev: NotificationEvent):
        """Layer 3: Windows TTS — only on WARNING/CRITICAL."""
        if not self.tts_on:
            return
        spoken = _format_voice(ev)
        # Run TTS in separate thread to avoid blocking
        t = threading.Thread(target=_speak, args=(spoken,), daemon=True)
        t.start()

    # ── Config ───────────────────────────────────────────────────────────────

    def update_config(self, tg_token: str = "", tg_chat_id: str = "",
                       tts_enabled: bool = False):
        self.tg_token   = tg_token
        self.tg_chat_id = tg_chat_id
        self.tts_on     = tts_enabled

    def test_telegram(self) -> bool:
        """Send a test message. Returns True if successful."""
        mid = _tg_send(self.tg_token, self.tg_chat_id,
                        "✅ HFT Pro Terminal connected successfully!\n"
                        "Guardian Bot notifications are active.")
        return mid is not None


# ── Thesis Integrity Engine ──────────────────────────────────────────────────

def calculate_thesis_integrity(entry_factors: dict, current_df,
                                option_type: str = "CE") -> dict:
    """
    Compare ENTRY factors against CURRENT factors.
    Measures how much of the original trade thesis remains valid.

    entry_factors: dict of {factor_name: {"points": N, "pass": bool}} at entry
    current_df:    current candle DataFrame

    Returns:
    {
      "integrity_pct": 75,    # % of factors still valid
      "still_passing": ["Trend","OI","Breadth"],
      "now_failing":   ["Delta","Gamma"],
      "summary": "Thesis 75% intact (2 factors lost)"
    }
    """
    empty = {"integrity_pct": 100, "still_passing": [], "now_failing": [],
             "summary": "Thesis check: insufficient data"}
    if not entry_factors or current_df is None or len(current_df) < 14:
        return empty

    try:
        import sys, os
        sys.path.insert(0, os.path.dirname(__file__))
        from market_intelligence import calculate_trade_confidence

        curr_cf      = calculate_trade_confidence(current_df, option_type=option_type)
        curr_factors = curr_cf.get("factors", {})

        still_passing = []
        now_failing   = []

        for fname, entry_data in entry_factors.items():
            was_passing = entry_data.get("pass", False)
            curr_pts    = curr_factors.get(fname, {}).get("points", 0)
            curr_pass   = curr_factors.get(fname, {}).get("pass", False)

            if was_passing and not curr_pass:
                now_failing.append(f"{fname}({curr_pts}/20)")
            elif was_passing and curr_pass:
                still_passing.append(fname)

        total_entry   = sum(1 for v in entry_factors.values() if v.get("pass"))
        still_valid   = len(still_passing)
        integrity_pct = int(still_valid / total_entry * 100) if total_entry > 0 else 100

        return {
            "integrity_pct": integrity_pct,
            "still_passing": still_passing,
            "now_failing":   now_failing,
            "should_exit":   integrity_pct < 60,
            "summary": (
                f"Thesis {'🟢' if integrity_pct>=75 else '🟡' if integrity_pct>=50 else '🔴'} "
                f"{integrity_pct}% intact "
                f"({'✅ ' if integrity_pct>=60 else '⚠ Exit recommended — '}"
                f"{len(now_failing)} factor{'s' if len(now_failing)!=1 else ''} "
                f"{'lost: '+', '.join(now_failing[:3]) if now_failing else 'holding'})"
            ),
        }
    except Exception as e:
        return {**empty, "summary": f"Thesis check error: {e}"}


# Module-level singleton notification manager (one per process)
_nm: Optional[NotificationManager] = None
_nm_lock = threading.Lock()


def _load_telegram_config() -> tuple:
    """
    Load Telegram credentials from telegram_config.env (auto-loading).
    Returns (bot_token, chat_id) — empty strings if not configured.
    """
    import os as _os
    token   = _os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = _os.getenv("TELEGRAM_CHAT_ID", "")
    try:
        _cfg = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)),
                              "telegram_config.env")
        if _os.path.exists(_cfg):
            with open(_cfg) as _f:
                for _line in _f:
                    _line = _line.strip()
                    if _line.startswith("#") or "=" not in _line:
                        continue
                    _k, _, _v = _line.partition("=")
                    _k, _v = _k.strip(), _v.strip()
                    if _k == "TELEGRAM_BOT_TOKEN" and _v:
                        token = _v
                    elif _k == "TELEGRAM_CHAT_ID" and _v:
                        chat_id = _v
    except Exception:
        pass
    return token, chat_id


def get_notification_manager(**kwargs) -> NotificationManager:
    """
    Get or create the module-level NotificationManager singleton.
    On first call, auto-loads Telegram credentials from telegram_config.env.
    The UI can still override by passing tg_token/tg_chat_id as kwargs.
    """
    global _nm
    with _nm_lock:
        if _nm is None:
            _auto_token, _auto_chat = _load_telegram_config()
            _defaults = {"tg_token": _auto_token, "tg_chat_id": _auto_chat}
            _defaults.update(kwargs)   # UI config takes precedence
            _nm = NotificationManager(**_defaults)
        elif kwargs:
            _nm.update_config(**kwargs)
    return _nm
