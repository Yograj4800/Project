from __future__ import annotations

import asyncio
import sys
from datetime import datetime
from html import escape

if sys.platform == "win32":
    try:
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    except AttributeError:
        pass

import streamlit as st

from mobile_control_adapter import (
    authenticate_mobile_user,
    get_mobile_access_metadata,
    issue_mobile_session_token,
    request_broker_reconnect,
    request_feed_recovery,
    request_pause_alerts,
    request_refresh_mobile_status,
    request_raise_sl,
    request_resume_alerts,
    request_trade_exit,
    request_websocket_restart,
    validate_mobile_session_token,
)
from mobile_state_adapter import (
    get_mobile_active_alerts,
    get_mobile_alert_history,
    get_mobile_control_status,
    get_mobile_guardian_state,
    get_mobile_live_status,
    get_mobile_pnl_summary,
    get_mobile_runtime_status,
    get_mobile_strategy_health_summary,
    get_mobile_system_health,
    get_recent_api_log_lines,
)


st.set_page_config(
    page_title="NSE AI Mobile Dashboard",
    page_icon="NSE",
    layout="wide",
    initial_sidebar_state="collapsed",
)

st.markdown(
    """
    <style>
    :root {
        --bg: #09111d;
        --panel: #0f1a2b;
        --panel-2: #132238;
        --panel-3: #0d1726;
        --border: #1e3658;
        --border-soft: rgba(77, 124, 190, 0.28);
        --text: #eef4ff;
        --muted: #9fb4cf;
        --good: #3cf27f;
        --warn: #ffcc3d;
        --bad: #ff5b66;
        --blue: #3d8bff;
        --chip: #10233d;
    }
    .stApp {
        background:
            radial-gradient(circle at top left, rgba(61,139,255,0.10), transparent 30%),
            radial-gradient(circle at top right, rgba(60,242,127,0.06), transparent 22%),
            linear-gradient(180deg, #050b15 0%, #09111d 38%, #07101a 100%);
        color: var(--text);
    }
    .block-container {
        max-width: 440px;
        padding-top: 2.35rem;
        padding-bottom: 2rem;
        padding-left: 0.72rem;
        padding-right: 0.72rem;
    }
    div[data-testid="stVerticalBlock"] > div:has(> .mobile-shell) {
        width: 100%;
    }
    .mobile-shell {
        color: var(--text);
    }
    .mobile-header {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 0.5rem;
        flex-wrap: nowrap;
        margin-bottom: 0.65rem;
    }
    .mobile-header-main {
        flex: 1 1 auto;
        min-width: 0;
    }
    .mobile-header-side {
        flex: 0 0 auto;
        display: flex;
        flex-direction: row;
        align-items: flex-end;
        gap: 0.25rem;
    }
    .mobile-header-title {
        font-size: 1rem;
        font-weight: 800;
        letter-spacing: 0.01em;
        line-height: 1.05;
        margin: 0;
    }
    .mobile-header-subtitle {
        color: var(--muted);
        font-size: 0.76rem;
        margin-top: 0.12rem;
    }
    .mobile-user-label {
        display: none;
    }
    .mobile-logout-link {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        min-height: 32px;
        padding: 0.34rem 0.72rem;
        border-radius: 12px;
        border: 1px solid rgba(92, 130, 192, 0.28);
        background: rgba(15, 26, 43, 0.92);
        color: var(--text);
        text-decoration: none;
        font-size: 0.74rem;
        font-weight: 700;
        white-space: nowrap;
    }
    .mobile-logout-link:hover {
        border-color: rgba(61, 139, 255, 0.55);
        color: var(--text);
    }
    .status-pill-row {
        display: flex;
        flex-wrap: wrap;
        gap: 0.28rem;
        margin-top: 0.28rem;
    }
    .status-pill {
        display: inline-flex;
        align-items: center;
        gap: 0.32rem;
        font-size: 0.62rem;
        font-weight: 700;
        padding: 0.18rem 0.42rem;
        border-radius: 999px;
        border: 1px solid var(--border-soft);
        background: var(--chip);
        white-space: nowrap;
    }
    .tone-good { color: var(--good); }
    .tone-warn { color: var(--warn); }
    .tone-bad { color: var(--bad); }
    .tone-neutral { color: #dce8fb; }
    .card-grid {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 0.5rem;
        margin-bottom: 0.62rem;
    }
    .status-grid {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 0.45rem;
        margin-bottom: 0.62rem;
    }
    .status-grid .mobile-card:last-child {
        grid-column: span 2;
    }
    .mobile-card {
        background: linear-gradient(180deg, rgba(15,26,43,0.98) 0%, rgba(11,19,33,0.98) 100%);
        border: 1px solid var(--border-soft);
        border-radius: 16px;
        padding: 0.58rem 0.64rem;
        box-shadow: 0 10px 30px rgba(0, 0, 0, 0.18);
        overflow: hidden;
    }
    .mobile-card-title {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 0.35rem;
        font-size: 0.62rem;
        color: var(--muted);
        text-transform: uppercase;
        letter-spacing: 0.06em;
        margin-bottom: 0.14rem;
    }
    .mobile-card-value {
        font-size: 0.9rem;
        font-weight: 800;
        line-height: 1.08;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
    }
    .mobile-card-note {
        margin-top: 0.12rem;
        color: var(--muted);
        font-size: 0.68rem;
        line-height: 1.25;
        word-break: break-word;
    }
    .market-card-value {
        font-size: 1.26rem;
        font-weight: 800;
        line-height: 1.05;
        letter-spacing: 0.01em;
    }
    .delta-text {
        margin-top: 0.18rem;
        font-size: 0.72rem;
        font-weight: 700;
    }
    .kpi-strip {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 0.42rem;
        background: linear-gradient(180deg, rgba(16,28,47,0.94) 0%, rgba(11,20,34,0.96) 100%);
        border: 1px solid rgba(92, 130, 192, 0.24);
        border-radius: 16px;
        padding: 0.58rem;
        margin-bottom: 0.7rem;
    }
    .kpi-item {
        padding: 0.05rem;
    }
    .kpi-label {
        color: var(--muted);
        font-size: 0.62rem;
        text-transform: uppercase;
        letter-spacing: 0.06em;
    }
    .kpi-value {
        color: var(--text);
        font-size: 0.82rem;
        font-weight: 800;
        margin-top: 0.08rem;
        white-space: nowrap;
    }
    .section-shell {
        margin-top: 0.15rem;
        margin-bottom: 0.62rem;
    }
    .section-head {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 0.65rem;
        margin-bottom: 0.42rem;
    }
    .section-title {
        font-size: 0.9rem;
        font-weight: 800;
        margin: 0;
    }
    .section-subtitle {
        color: var(--muted);
        font-size: 0.72rem;
        margin-top: 0.08rem;
    }
    .alert-shell {
        border-radius: 16px;
        border: 1px solid rgba(60, 242, 127, 0.42);
        background: linear-gradient(180deg, rgba(11, 23, 37, 0.98) 0%, rgba(9, 18, 30, 0.98) 100%);
        padding: 0.72rem;
        margin-bottom: 0.62rem;
    }
    .alert-shell.closed {
        border-color: rgba(92, 130, 192, 0.24);
    }
    .alert-top {
        display: flex;
        align-items: flex-start;
        justify-content: space-between;
        gap: 0.55rem;
        margin-bottom: 0.48rem;
    }
    .alert-contract {
        font-size: 0.88rem;
        font-weight: 800;
        line-height: 1.2;
        word-break: break-word;
    }
    .alert-strategy {
        color: #ffab52;
        font-size: 0.8rem;
        font-weight: 700;
        margin-top: 0.18rem;
    }
    .alert-meta {
        color: var(--muted);
        font-size: 0.72rem;
        margin-top: 0.16rem;
        line-height: 1.28;
    }
    .alert-ltp-block {
        text-align: right;
        min-width: 74px;
    }
    .alert-ltp-label {
        font-size: 0.64rem;
        color: var(--muted);
        text-transform: uppercase;
        letter-spacing: 0.05em;
    }
    .alert-ltp {
        font-size: 1.28rem;
        font-weight: 800;
        line-height: 1.05;
        margin-top: 0.12rem;
    }
    .alert-mini-grid {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 0.42rem;
        margin-top: 0.55rem;
    }
    .alert-mini-item {
        background: rgba(16, 34, 56, 0.62);
        border: 1px solid rgba(92, 130, 192, 0.18);
        border-radius: 12px;
        padding: 0.5rem 0.54rem;
    }
    .mini-item-label {
        font-size: 0.62rem;
        color: var(--muted);
        text-transform: uppercase;
        letter-spacing: 0.05em;
    }
    .mini-item-value {
        margin-top: 0.12rem;
        font-size: 0.82rem;
        font-weight: 800;
        word-break: break-word;
    }
    .summary-row {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 0.55rem;
        padding: 0.58rem 0.64rem;
        border-radius: 14px;
        border: 1px solid rgba(92, 130, 192, 0.24);
        background: linear-gradient(180deg, rgba(16, 28, 47, 0.85) 0%, rgba(11, 20, 34, 0.92) 100%);
        margin-bottom: 0.48rem;
    }
    .summary-left {
        min-width: 0;
    }
    .summary-title {
        font-size: 0.82rem;
        font-weight: 800;
        line-height: 1.2;
        word-break: break-word;
    }
    .summary-note {
        margin-top: 0.12rem;
        font-size: 0.7rem;
        color: var(--muted);
        line-height: 1.22;
    }
    .summary-right {
        text-align: right;
        min-width: 68px;
    }
    .summary-right-value {
        font-size: 0.84rem;
        font-weight: 800;
        line-height: 1.1;
    }
    .micro-grid {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 0.42rem;
        margin-bottom: 0.62rem;
    }
    .health-card {
        border-radius: 14px;
        border: 1px solid rgba(92, 130, 192, 0.22);
        background: rgba(12, 21, 35, 0.92);
        padding: 0.56rem 0.62rem;
    }
    .health-name {
        font-size: 0.8rem;
        font-weight: 800;
        margin-bottom: 0.18rem;
    }
    .health-line {
        color: var(--muted);
        font-size: 0.68rem;
        line-height: 1.22;
        word-break: break-word;
    }
    .helper-note {
        font-size: 0.82rem;
        color: var(--muted);
        line-height: 1.45;
        margin-top: 0.25rem;
        margin-bottom: 0.45rem;
    }
    .sticky-note {
        font-size: 0.78rem;
        color: var(--muted);
        text-align: center;
        margin-top: 1rem;
    }
    div[data-testid="stVerticalBlock"] > div:has(> .quick-actions-anchor) div[data-testid="stHorizontalBlock"] {
        display: grid !important;
        grid-template-columns: repeat(2, minmax(0, 1fr)) !important;
        gap: 0.55rem !important;
        align-items: stretch !important;
    }
    div[data-testid="stVerticalBlock"] > div:has(> .quick-actions-anchor) div[data-testid="stHorizontalBlock"] > div {
        width: auto !important;
        min-width: 0 !important;
        flex: 1 1 0 !important;
    }
    div[data-testid="stPills"] {
        margin-top: 0.08rem;
        margin-bottom: 0.7rem;
    }
    div[data-testid="stPills"] [role="radiogroup"] {
        display: flex;
        flex-wrap: nowrap;
        column-gap: -0.75rem;
        overflow-x: auto;
        padding-bottom: 0.08rem;
        scrollbar-width: none;
        width: fit-content;
        min-width: 100%;
    }
    div[data-testid="stPills"] [role="radiogroup"]::-webkit-scrollbar {
        display: none;
    }
    div[data-testid="stPills"] [role="radio"] {
        border-radius: 14px;
        min-height: 29px;
        padding: 0.1rem 0.16rem;
        border: 1px solid rgba(92, 130, 192, 0.22);
        background: rgba(15, 26, 43, 0.92);
        font-weight: 700;
        font-size: 0.48rem;
        white-space: nowrap;
        flex: 0 0 auto;
        margin-right: -0.08rem;
    }
    div[data-testid="stPills"] [role="radio"][aria-checked="true"] {
        border-color: rgba(255, 96, 96, 0.75);
        box-shadow: inset 0 0 0 1px rgba(255, 96, 96, 0.18);
    }
    div[data-testid="stButton"] > button {
        min-height: 42px;
        border-radius: 14px;
        font-weight: 700;
    }
    div[data-testid="stMetric"] {
        border: 1px solid rgba(92, 130, 192, 0.24);
        border-radius: 16px;
        background: rgba(12, 21, 35, 0.92);
        padding: 0.65rem 0.75rem;
    }
    div[data-testid="stExpander"] {
        border: 1px solid rgba(92, 130, 192, 0.18);
        border-radius: 16px;
        overflow: hidden;
        background: rgba(10, 19, 31, 0.88);
    }
    @media (min-width: 390px) {
        .status-grid {
            grid-template-columns: repeat(3, minmax(0, 1fr));
        }
        .status-grid .mobile-card:nth-child(4),
        .status-grid .mobile-card:nth-child(5) {
            grid-column: span 1;
        }
        .status-grid .mobile-card:last-child {
            grid-column: span 1;
        }
        .card-grid {
            grid-template-columns: repeat(2, minmax(0, 1fr));
        }
        .kpi-strip {
            grid-template-columns: repeat(5, minmax(0, 1fr));
        }
    }
    @media (max-width: 360px) {
        .block-container {
            padding-top: 2.7rem;
            padding-left: 0.58rem;
            padding-right: 0.58rem;
        }
        .mobile-header {
            gap: 0.38rem;
        }
        .mobile-header-title {
            font-size: 0.92rem;
        }
        .mobile-header-subtitle {
            font-size: 0.68rem;
        }
        .mobile-logout-link {
            min-height: 30px;
            padding: 0.22rem 0.56rem;
            font-size: 0.68rem;
        }
        div[data-testid="stVerticalBlock"] > div:has(> .quick-actions-anchor) div[data-testid="stHorizontalBlock"] {
            gap: 0.45rem !important;
        }
        div[data-testid="stPills"] [role="radiogroup"] {
            gap: 0;
            column-gap: -0.75rem;
        }
        div[data-testid="stPills"] [role="radio"] {
            min-height: 28px;
            padding: 0.08rem 0.14rem;
            font-size: 0.44rem;
            margin-right: -0.08rem;
        }
        .mobile-card-value {
            font-size: 0.84rem;
        }
        .market-card-value {
            font-size: 1.14rem;
        }
        .alert-ltp {
            font-size: 1.08rem;
        }
    }
    </style>
    """,
    unsafe_allow_html=True,
)


DESKTOP_HEARTBEAT_MAX_AGE_SEC = 45.0


NAV_ITEMS = [
    ("LIVE", "LIVE"),
    ("ALERTS", "ALERT"),
    ("GUARDIAN", "GUARD"),
    ("P&L", "P&L"),
    ("HEALTH", "HEALTH"),
    ("CONTROL", "CONTROL"),
]


def _safe_float(value, default: float = 0.0) -> float:
    try:
        if value in (None, "", "—"):
            return default
        return float(value)
    except Exception:
        return default


def _safe_int(value, default: int = 0) -> int:
    try:
        if value in (None, "", "—"):
            return default
        return int(float(value))
    except Exception:
        return default


def _parse_dt(value) -> datetime | None:
    if value in (None, "", "—"):
        return None
    try:
        return datetime.fromisoformat(str(value))
    except Exception:
        return None


def _fmt_time(value, fallback: str = "N/A") -> str:
    parsed = _parse_dt(value)
    if parsed is not None:
        return parsed.strftime("%H:%M:%S")
    text = str(value or "").strip()
    return text or fallback


def _fmt_age(seconds, *, compact: bool = False) -> str:
    if seconds in (None, "", "—"):
        return "N/A"
    seconds = _safe_float(seconds)
    if seconds < 1:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{seconds:.0f}s" if compact else f"{seconds:.1f}s"
    if seconds < 3600:
        minutes = seconds / 60
        return f"{minutes:.0f}m" if compact else f"{minutes:.1f}m"
    hours = seconds / 3600
    return f"{hours:.1f}h"


def _fmt_latency_ms(value) -> str:
    if value in (None, "", "—"):
        return "N/A"
    return f"{_safe_float(value):.0f} ms"


def _desktop_runtime_health(runtime: dict) -> dict:
    generated_at = _parse_dt(runtime.get("generated_at"))
    if generated_at is None:
        return {
            "running": False,
            "age_sec": None,
            "message": "Desktop not running. No desktop status heartbeat has been published yet.",
        }
    age_sec = max(0.0, (datetime.now() - generated_at).total_seconds())
    running = age_sec <= DESKTOP_HEARTBEAT_MAX_AGE_SEC
    if running:
        return {
            "running": True,
            "age_sec": age_sec,
            "message": f"Desktop connected. Last update {_fmt_age(age_sec, compact=True)} ago.",
        }
    return {
        "running": False,
        "age_sec": age_sec,
        "message": f"Desktop not running. Last desktop update was {_fmt_age(age_sec, compact=True)} ago.",
    }


def _fmt_pct(value) -> str:
    return f"{_safe_float(value):+.2f}%"


def _fmt_inr(value, *, signed: bool = False, compact: bool = False) -> str:
    amount = _safe_float(value)
    prefix = "-" if amount < 0 else "+"
    abs_amount = abs(amount)
    if compact:
        if abs_amount >= 100000:
            rendered = f"₹{abs_amount / 100000:.2f}L"
        elif abs_amount >= 1000:
            rendered = f"₹{abs_amount / 1000:.1f}K"
        else:
            rendered = f"₹{abs_amount:,.0f}" if abs_amount >= 100 else f"₹{abs_amount:,.2f}"
        if signed:
            return f"{prefix}{rendered}" if amount != 0 else rendered
        return f"-{rendered}" if amount < 0 else rendered
    if signed:
        return f"₹{amount:+,.2f}"
    return f"₹{amount:,.2f}"


def _delta_html(value, *, currency: bool = False, pct: bool = False) -> str:
    numeric = _safe_float(value)
    tone = "tone-good" if numeric > 0 else "tone-bad" if numeric < 0 else "tone-neutral"
    if currency:
        label = _fmt_inr(numeric, signed=True)
    elif pct:
        label = _fmt_pct(numeric)
    else:
        label = str(value)
    return f"<div class='delta-text {tone}'>{escape(label)}</div>"


def _status_tone(status: str) -> str:
    token = str(status or "").upper()
    if token in {"CONNECTED", "LIVE", "HEALTHY", "ACTIVE", "SUCCESS", "OPEN", "READY", "FRESH", "CLOSED"}:
        return "tone-good"
    if token in {"DEGRADED", "STALE", "PENDING", "QUEUED", "RUNNING", "SYNCING", "RECOVERING", "SLOW", "BLOCKED"}:
        return "tone-warn"
    if token in {"DISCONNECTED", "FAILED", "ERROR", "MISSING", "REJECTED", "NOT_WIRED"}:
        return "tone-bad"
    return "tone-neutral"


def _status_pill(label: str, status: str) -> str:
    tone = _status_tone(status)
    label_text = str(label or "").strip()
    status_text = str(status or "UNKNOWN").strip()
    text = status_text if label_text.upper() == status_text.upper() else f"{label_text}: {status_text}"
    return f"<span class='status-pill {tone}'>{escape(text)}</span>"


def _metric_card_html(title: str, value: str, note: str = "", *, tone: str = "tone-neutral", large: bool = False) -> str:
    value_class = "market-card-value" if large else "mobile-card-value"
    note_html = f"<div class='mobile-card-note'>{escape(note)}</div>" if note else ""
    return (
        "<div class='mobile-card'>"
        f"<div class='mobile-card-title'>{escape(title)}</div>"
        f"<div class='{value_class} {tone}'>{escape(value)}</div>"
        f"{note_html}"
        "</div>"
    )


def _render_html_grid(cards: list[str], *, status_grid: bool = False) -> None:
    if not cards:
        return
    css_class = "status-grid" if status_grid else "card-grid"
    st.markdown(f"<div class='{css_class}'>{''.join(cards)}</div>", unsafe_allow_html=True)


def _logout() -> None:
    st.session_state["mobile_authenticated"] = False
    st.session_state["mobile_auth_expires_at"] = None
    st.session_state["mobile_username"] = ""
    try:
        del st.query_params["mobile_session"]
    except Exception:
        pass
    try:
        del st.query_params["mobile_logout"]
    except Exception:
        pass


def _set_page(page_key: str) -> None:
    st.session_state["mobile_page"] = page_key
    st.rerun()


def _auth_guard() -> bool:
    meta = get_mobile_access_metadata()
    if not meta["configured"]:
        st.error("Mobile access is not configured.")
        st.code("python mobile_control_adapter.py --init", language="bash")
        st.caption(f"Expected config file: {meta['config_path']}")
        return False

    session_token = str(st.query_params.get("mobile_session", "")).strip()
    if not st.session_state.get("mobile_authenticated") and session_token:
        ok, username, expires = validate_mobile_session_token(session_token)
        if ok:
            st.session_state["mobile_authenticated"] = True
            st.session_state["mobile_auth_expires_at"] = expires.isoformat() if expires else None
            st.session_state["mobile_username"] = username

    expires_at = st.session_state.get("mobile_auth_expires_at")
    if st.session_state.get("mobile_authenticated") and expires_at:
        try:
            if datetime.now() >= datetime.fromisoformat(str(expires_at)):
                _logout()
                st.warning("Session expired. Please log in again.")
        except Exception:
            _logout()

    if st.session_state.get("mobile_authenticated"):
        return True

    st.markdown("<div class='mobile-shell'>", unsafe_allow_html=True)
    st.markdown(
        "<h1 class='mobile-header-title'>NSE AI Mobile Dashboard</h1>"
        "<div class='mobile-header-subtitle'>Passive mobile monitor for the desktop trading engine.</div>",
        unsafe_allow_html=True,
    )
    with st.form("mobile_login_form", clear_on_submit=False):
        username = st.text_input("Username")
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Log in", use_container_width=True, type="primary")
        if submitted:
            ok, message, expires = authenticate_mobile_user(username, password)
            if ok:
                session_token, session_expires = issue_mobile_session_token(username)
                st.session_state["mobile_authenticated"] = True
                effective_expires = session_expires or expires
                st.session_state["mobile_auth_expires_at"] = effective_expires.isoformat() if effective_expires else None
                st.session_state["mobile_username"] = username
                if session_token:
                    st.query_params["mobile_session"] = session_token
                st.rerun()
            else:
                st.error(message)
    st.caption("Use Tailscale plus this local password layer for phone access.")
    st.markdown("</div>", unsafe_allow_html=True)
    return False


def _render_header(live: dict, runtime: dict) -> None:
    query_params = st.query_params
    if str(query_params.get("mobile_logout", "")).strip() == "1":
        _logout()
        try:
            del query_params["mobile_logout"]
        except Exception:
            query_params.clear()
        st.rerun()

    generated_at = runtime.get("generated_at")
    phase = str(live.get("market", {}).get("market_phase") or "CLOSED")
    data_status = str(live.get("status", {}).get("market_data") or "UNKNOWN")
    version = runtime.get("application_version", "V96d")
    build = runtime.get("desktop_build_version", "1.0.0")
    username = st.session_state.get("mobile_username", "")
    pills = "".join(
        [
            _status_pill("Market", phase),
            _status_pill("Data", data_status),
        ]
    )
    user_html = f"<div class='mobile-user-label'>User: {escape(str(username))}</div>" if username else ""
    st.markdown(
        (
            "<div class='mobile-header'>"
            "<div class='mobile-header-main'>"
            "<div class='mobile-header-title'>NSE AI Mobile Dashboard</div>"
            f"<div class='mobile-header-subtitle'>{escape(version)} • Desktop {escape(build)}</div>"
            f"<div class='status-pill-row'>{pills}</div>"
            "</div>"
            "<div class='mobile-header-side'>"
            f"{user_html}"
            "<a class='mobile-logout-link' href='?mobile_logout=1' target='_self'>Logout</a>"
            "</div>"
            "</div>"
        ),
        unsafe_allow_html=True,
    )


def _render_nav() -> str:
    current = st.session_state.get("mobile_page", "LIVE")
    labels = {page_key: label for page_key, label in NAV_ITEMS}
    selected = st.pills(
        "Sections",
        options=[page_key for page_key, _ in NAV_ITEMS],
        default=current,
        format_func=lambda page_key: labels.get(page_key, page_key),
        key="mobile_nav_pills",
        label_visibility="collapsed",
        selection_mode="single",
    )
    if selected and selected != current:
        st.session_state["mobile_page"] = selected
        current = selected
    return current


def _render_status_cards(live: dict) -> None:
    status = live.get("status", {})
    pnl = live.get("pnl", {})
    broker_message = str(status.get("broker_message") or "").replace("Connected as ", "").strip()
    cards = [
        _metric_card_html("Broker", str(status.get("broker", "UNKNOWN")), broker_message or "Desktop engine"),
        _metric_card_html("Feed", str(status.get("websocket", "UNKNOWN")), _fmt_latency_ms(live.get("market", {}).get("refresh_latency_ms")), tone=_status_tone(status.get("websocket", ""))),
        _metric_card_html("Data", str(status.get("market_data", "UNKNOWN")), f"Lag: {_fmt_age(live.get('market', {}).get('cache_age_seconds'), compact=True)}", tone=_status_tone(status.get("market_data", ""))),
        _metric_card_html("Guardian", str(status.get("guardian", "UNKNOWN")), f"{_safe_int(live.get('guardian', {}).get('active_count', 0))} bot", tone=_status_tone(status.get("guardian", ""))),
        _metric_card_html("P&L", _fmt_inr(pnl.get("total_inr", 0.0), signed=True, compact=True), f"Realized: {_fmt_inr(pnl.get('realized_inr', 0.0), signed=True, compact=True)}", tone="tone-good" if _safe_float(pnl.get("total_inr", 0.0)) >= 0 else "tone-bad"),
    ]
    _render_html_grid(cards, status_grid=True)


def _render_market_snapshot(live: dict) -> None:
    market = live.get("market", {})
    cards = [
        _metric_card_html("Market Phase", str(market.get("market_phase", "CLOSED")), "09:15:00 - 15:30:00", tone=_status_tone(market.get("market_phase", ""))),
        _metric_card_html("Tick Freshness", f"Spot { _fmt_age(market.get('spot_age_seconds'), compact=True) }", f"CE { _fmt_age(market.get('ce_age_seconds'), compact=True) } • PE { _fmt_age(market.get('pe_age_seconds'), compact=True) }"),
        _metric_card_html("ATM Strike", str(_safe_int(market.get("atm_strike", 0))), f"Expiry: {market.get('expiry') or 'N/A'}"),
        (
            "<div class='mobile-card'>"
            "<div class='mobile-card-title'>NIFTY 50</div>"
            f"<div class='market-card-value'>{escape(_fmt_inr(market.get('spot_price', 0.0)))}</div>"
            f"<div class='mobile-card-note'>Source: {escape(str(market.get('spot_source', 'UNKNOWN')))} • Age: {escape(_fmt_age(market.get('spot_age_seconds'), compact=True))}</div>"
            "</div>"
        ),
        _metric_card_html(
            "ATM CE",
            _fmt_inr(market.get("ce_ltp", 0.0)),
            f"{market.get('ce_symbol', 'N/A')} | {market.get('ce_source', 'UNKNOWN')} | { _fmt_age(market.get('ce_age_seconds'), compact=True) }",
            tone="tone-good" if _safe_float(market.get("ce_ltp", 0.0)) > 0 else "tone-neutral",
            large=True,
        ),
        _metric_card_html(
            "ATM PE",
            _fmt_inr(market.get("pe_ltp", 0.0)),
            f"{market.get('pe_symbol', 'N/A')} | {market.get('pe_source', 'UNKNOWN')} | { _fmt_age(market.get('pe_age_seconds'), compact=True) }",
            tone="tone-bad" if _safe_float(market.get("pe_ltp", 0.0)) > 0 else "tone-neutral",
            large=True,
        ),
    ]
    _render_html_grid(cards)


def _render_kpi_strip(live: dict) -> None:
    market = live.get("market", {})
    status = live.get("status", {})
    strategy = live.get("strategy", {})
    guardian = live.get("guardian", {})
    pnl = live.get("pnl", {})

    items = [
        ("Cache Age", _fmt_age(market.get("cache_age_seconds"), compact=True)),
        ("Refresh", _fmt_latency_ms(market.get("refresh_latency_ms"))),
        ("Alerts", str(_safe_int(status.get("active_alert_count", 0)))),
        ("Strategies", f"{_safe_int(strategy.get('healthy', 0))}/{_safe_int(strategy.get('total', 13))}"),
        ("Today P&L", _fmt_inr(pnl.get("total_inr", 0.0), signed=True, compact=True)),
    ]
    html = "".join(
        f"<div class='kpi-item'><div class='kpi-label'>{escape(label)}</div><div class='kpi-value'>{escape(value)}</div></div>"
        for label, value in items
    )
    st.markdown(f"<div class='kpi-strip'>{html}</div>", unsafe_allow_html=True)
    if status.get("alerts_paused"):
        st.warning("New alert registration is currently paused at the desktop engine.")
    if guardian.get("status") == "STALE":
        st.warning("Guardian is published but not fully active. Watch the desktop engine status.")


def _compute_alert_pnl_pct(alert: dict) -> float:
    entry = _safe_float(alert.get("entry_price", 0.0))
    current = _safe_float(alert.get("current_price", entry))
    if entry <= 0:
        return 0.0
    return ((current - entry) / entry) * 100.0


def _render_alert_card(alert: dict, *, details_key: str, show_actions: bool = True) -> None:
    status = str(alert.get("status", "OPEN") or "OPEN")
    contract = str(alert.get("contract", "UNKNOWN") or "UNKNOWN")
    trade_id = str(alert.get("trade_id", contract) or contract)
    alert_id = str(alert.get("alert_id", trade_id) or trade_id)
    strategy_name = str(alert.get("strategy", "N/A") or "N/A")
    direction = str(alert.get("direction", "WAIT") or "WAIT")
    entry = _fmt_inr(alert.get("entry_price", 0.0))
    ltp = _fmt_inr(alert.get("current_price", 0.0))
    pnl_pct = _compute_alert_pnl_pct(alert)
    pnl_inr = _safe_float(alert.get("current_pnl_inr", 0.0))
    tone = "tone-good" if pnl_pct >= 0 else "tone-bad"
    health_metric = dict(alert.get("health_metric", {}) or {})
    survival_metric = dict(alert.get("survival_metric", {}) or {})
    health = health_metric.get("display", alert.get("health_score", "N/A"))
    survival = survival_metric.get("display", alert.get("survival_score", "N/A"))
    confidence = alert.get("confidence_score", "N/A")
    updated = _fmt_time(alert.get("last_update") or alert.get("entry_time"))
    source = str(alert.get("price_source", "UNKNOWN") or "UNKNOWN")
    price_age = _fmt_age(alert.get("guardian_price_age_sec") or alert.get("price_last_update_age_sec"), compact=True)
    control_requests = get_mobile_control_status().get("requests", [])
    runtime = get_mobile_runtime_status()
    exit_request = _latest_trade_request(control_requests, "EXIT_TRADE", contract)
    sl_request = _latest_trade_request(control_requests, "RAISE_SL", contract)
    exit_busy = _trade_request_active(control_requests, "EXIT_TRADE", contract)
    sl_busy = _trade_request_active(control_requests, "RAISE_SL", contract)

    mini_items = [
        ("Orig SL", _fmt_inr(alert.get("stop_loss", 0.0))),
        ("Manual SL", _fmt_inr(alert.get("manual_sl", 0.0))),
        ("Guardian SL", _fmt_inr(alert.get("guardian_dynamic_sl", alert.get("trail_stop_loss", alert.get("stop_loss", 0.0))))),
        ("Authority SL", _fmt_inr(alert.get("authority_protection_sl", 0.0))),
        ("Effective SL", _fmt_inr(alert.get("effective_sl", alert.get("trail_stop_loss", alert.get("stop_loss", 0.0))))),
        ("Target", _fmt_inr(alert.get("current_target", alert.get("target", 0.0)))),
        ("Health", str(health) if health not in (None, "", "N/A") else "N/A"),
        ("P&L", _fmt_inr(pnl_inr, signed=True, compact=True)),
        ("Survival", str(survival) if survival not in (None, "", "N/A") else "N/A"),
        ("Conf", f"{confidence}/100" if confidence not in (None, "", "N/A") else "N/A"),
        ("Guard", str(alert.get("guardian_operational_status", "UNKNOWN") or "UNKNOWN")),
        ("Price Age", price_age),
        ("Auth Eval", _fmt_age(alert.get("authority_last_eval_age_sec"), compact=True)),
        ("Update", updated),
    ]
    grid_html = "".join(
        "<div class='alert-mini-item'>"
        f"<div class='mini-item-label'>{escape(label)}</div>"
        f"<div class='mini-item-value'>{escape(value)}</div>"
        "</div>"
        for label, value in mini_items
    )
    st.markdown(
        (
            f"<div class='alert-shell {'closed' if status.upper() == 'CLOSED' else ''}'>"
            "<div class='alert-top'>"
            "<div>"
            f"{_status_pill(status.upper(), status.upper())}"
            f"<div class='alert-contract'>{escape(contract)}</div>"
            f"<div class='alert-strategy'>🔥 {escape(strategy_name)}</div>"
            f"<div class='alert-meta'>{escape(direction)} • Entry {escape(entry)} • Source {escape(source)}</div>"
            "</div>"
            "<div class='alert-ltp-block'>"
            "<div class='alert-ltp-label'>LTP</div>"
            f"<div class='alert-ltp {tone}'>{escape(ltp)}</div>"
            f"{_delta_html(pnl_pct, pct=True)}"
            "</div>"
            "</div>"
            f"<div class='alert-mini-grid'>{grid_html}</div>"
            "</div>"
        ),
        unsafe_allow_html=True,
    )
    if alert.get("guardian_risk_engine_degraded"):
        degraded_metrics = ", ".join(list(alert.get("guardian_degraded_metrics", []) or [])) or "unknown"
        st.caption(f"Risk engine degraded: {degraded_metrics}")
    if show_actions:
        c1, c2, c3 = st.columns(3, gap="small")
        with c1:
            if st.button("Guardian Details", key=f"guardian_{details_key}", use_container_width=True):
                st.session_state["mobile_focus_contract"] = contract
                _set_page("GUARDIAN")
        with c2:
            if st.button("Raise SL", key=f"raise_sl_{details_key}", use_container_width=True, disabled=sl_busy):
                st.session_state[f"mobile_raise_sl_open_{details_key}"] = not st.session_state.get(f"mobile_raise_sl_open_{details_key}", False)
        with c3:
            if st.button("EXIT IN PROGRESS" if exit_busy else "EXIT TRADE", key=f"exit_trade_{details_key}", use_container_width=True, disabled=exit_busy):
                st.session_state[f"mobile_exit_confirm_{details_key}"] = True

        if st.session_state.get(f"mobile_exit_confirm_{details_key}", False):
            st.warning(
                f"Contract {contract} | Strategy {strategy_name} | Entry {entry} | LTP {ltp} | "
                f"P&L {_fmt_pct(pnl_pct)} | Price Source {source} | Price Age {price_age}"
            )
            x1, x2 = st.columns(2, gap="small")
            with x1:
                if st.button("CANCEL", key=f"exit_cancel_{details_key}", use_container_width=True):
                    st.session_state[f"mobile_exit_confirm_{details_key}"] = False
                    st.rerun()
            with x2:
                if st.button("CONFIRM EXIT", key=f"exit_confirm_{details_key}", type="primary", use_container_width=True):
                    if _desktop_control_unavailable(runtime):
                        return
                    _handle_control_result(request_trade_exit(trade_id=trade_id, alert_id=alert_id, contract=contract))
                    st.session_state[f"mobile_exit_confirm_{details_key}"] = False
                    st.rerun()

        if st.session_state.get(f"mobile_raise_sl_open_{details_key}", False):
            st.caption(
                f"Current SL {_fmt_inr(alert.get('stop_loss', 0.0))} | Effective SL {_fmt_inr(alert.get('effective_sl', 0.0))} | "
                f"Entry {entry} | Current LTP {ltp}"
            )
            requested_sl = st.number_input(
                "New SL input",
                min_value=0.0,
                value=float(max(_safe_float(alert.get("manual_sl", 0.0)), _safe_float(alert.get("effective_sl", 0.0))) or 0.0),
                step=0.05,
                format="%.2f",
                key=f"sl_input_{details_key}",
            )
            y1, y2 = st.columns(2, gap="small")
            with y1:
                if st.button("CANCEL", key=f"sl_cancel_{details_key}", use_container_width=True):
                    st.session_state[f"mobile_raise_sl_open_{details_key}"] = False
                    st.rerun()
            with y2:
                if st.button("SUBMIT SL", key=f"sl_submit_{details_key}", type="primary", use_container_width=True, disabled=sl_busy):
                    if _desktop_control_unavailable(runtime):
                        return
                    _handle_control_result(
                        request_raise_sl(
                            trade_id=trade_id,
                            alert_id=alert_id,
                            contract=contract,
                            old_sl=_safe_float(alert.get("effective_sl", 0.0)),
                            requested_sl=float(requested_sl or 0.0),
                        )
                    )
                    st.session_state[f"mobile_raise_sl_open_{details_key}"] = False
                    st.rerun()

        _render_trade_request_status(exit_request, "Exit Request")
        _render_trade_request_status(sl_request, "Raise SL")


def _render_history_row(item: dict) -> None:
    contract = str(item.get("contract", "UNKNOWN") or "UNKNOWN")
    strategy_name = str(item.get("strategy", "N/A") or "N/A")
    status = str(item.get("status", "UNKNOWN") or "UNKNOWN")
    pnl = _safe_float(item.get("pnl_inr", 0.0))
    tone = "tone-good" if pnl >= 0 else "tone-bad"
    exit_price = _fmt_inr(item.get("exit", item.get("current_price", 0.0)))
    entry_price = _fmt_inr(item.get("entry", item.get("entry_price", 0.0)))
    invested = _fmt_inr(item.get("invested_amount", 0.0), compact=True) if _safe_float(item.get("invested_amount"), 0.0) > 0 else "N/A"
    roi_pct = _fmt_pct(item.get("roi_pct", 0.0)) if _safe_float(item.get("invested_amount"), 0.0) > 0 else "N/A"
    exit_time = _fmt_time(item.get("exit_time") or item.get("time") or item.get("entry_time"))
    summary_lines = [
        f"{strategy_name} • Exit {exit_time}",
        f"Entry {entry_price} • Exit {exit_price}",
        f"Invested {invested}",
    ]
    summary_html = "".join(f"<div class='summary-note'>{escape(line)}</div>" for line in summary_lines)
    st.markdown(
        (
            "<div class='summary-row'>"
            "<div class='summary-left'>"
            f"{_status_pill(status, status)}"
            f"<div class='summary-title'>{escape(contract)}</div>"
            f"{summary_html}"
            "</div>"
            "<div class='summary-right'>"
            f"<div class='summary-right-value'>{escape(_fmt_inr(pnl, signed=True, compact=True))}</div>"
            f"<div class='summary-note'>P&L ₹</div>"
            f"<div class='summary-note {tone}'>{escape(roi_pct)}</div>"
            f"<div class='summary-note'>ROI %</div>"
            "</div>"
            "</div>"
        ),
        unsafe_allow_html=True,
    )


def _latest_request_for(requests: list[dict], request_type: str) -> dict | None:
    for item in requests:
        if str(item.get("request_type", "")).upper() == request_type:
            return item
    return None


def _request_active(requests: list[dict], request_type: str) -> bool:
    item = _latest_request_for(requests, request_type)
    if not item:
        return False
    return str(item.get("status", "")).upper() in {"QUEUED", "RUNNING", "PENDING", "PROCESSING"}


def _latest_trade_request(requests: list[dict], request_type: str, contract: str) -> dict | None:
    for item in requests:
        if str(item.get("request_type", "")).upper() != request_type:
            continue
        payload = dict(item.get("request_payload", {}) or {})
        item_contract = str(payload.get("contract", "") or item.get("contract", "") or "").strip()
        if item_contract == str(contract or "").strip():
            return item
    return None


def _trade_request_active(requests: list[dict], request_type: str, contract: str) -> bool:
    item = _latest_trade_request(requests, request_type, contract)
    if not item:
        return False
    return str(item.get("status", "")).upper() in {"QUEUED", "RUNNING", "PENDING", "PROCESSING"}


def _render_trade_request_status(item: dict | None, heading: str) -> None:
    if not item:
        return
    status = str(item.get("status", "UNKNOWN") or "UNKNOWN")
    note = str(item.get("result") or item.get("result_message") or item.get("error") or "Awaiting desktop engine").strip()
    st.markdown(
        f"<div class='helper-note'><b>{escape(heading)}</b>: {escape(status)} | Requested {escape(_fmt_time(item.get('requested_at')))} | ACK {escape(str(item.get('ack', 'N/A') or 'N/A'))} | {escape(note)}</div>",
        unsafe_allow_html=True,
    )
    detail_parts = []
    if item.get("applied_value") not in (None, ""):
        detail_parts.append(f"Applied {item.get('applied_value')}")
    if item.get("effective_value") not in (None, ""):
        detail_parts.append(f"Effective {item.get('effective_value')}")
    if item.get("exit_price") not in (None, ""):
        detail_parts.append(f"Exit ₹{_safe_float(item.get('exit_price')):.2f}")
    if item.get("completed_at"):
        detail_parts.append(f"Completed {_fmt_time(item.get('completed_at'))}")
    if detail_parts:
        st.caption(" | ".join(detail_parts))


def _handle_control_result(result: dict) -> None:
    status = str(result.get("status", "")).upper()
    message = str(result.get("result_message", "") or "Request processed.")
    if result.get("accepted") or status == "SUCCESS":
        st.success(message)
    elif status in {"QUEUED", "RUNNING", "PENDING", "PROCESSING"}:
        st.info(message)
    elif status == "NOT_WIRED":
        st.warning(message)
    else:
        st.error(message)


def _desktop_control_unavailable(runtime: dict) -> bool:
    health = _desktop_runtime_health(runtime)
    if health["running"]:
        return False
    st.warning(health["message"])
    return True


def _render_quick_actions(control_status: dict, runtime: dict) -> None:
    requests = control_status.get("requests", [])
    desktop_health = _desktop_runtime_health(runtime)
    desktop_running = desktop_health["running"]
    sync_busy = desktop_running and _request_active(requests, "RECOVER_FEED")
    ws_busy = desktop_running and _request_active(requests, "WEBSOCKET_RESTART")
    pause_busy = desktop_running and (_request_active(requests, "PAUSE_ALERTS") or _request_active(requests, "RESUME_ALERTS"))
    if not desktop_running:
        st.warning(desktop_health["message"])

    st.markdown("<div class='quick-actions-anchor'></div>", unsafe_allow_html=True)
    c1, c2 = st.columns(2, gap="small")
    with c1:
        if st.button("Sync Data Feed", use_container_width=True, type="primary", disabled=sync_busy):
            if _desktop_control_unavailable(runtime):
                return
            _handle_control_result(request_feed_recovery("NIFTY 50", "5m"))
            st.rerun()
    with c2:
        if st.button("WS Restart", use_container_width=True, disabled=ws_busy):
            if _desktop_control_unavailable(runtime):
                return
            _handle_control_result(request_websocket_restart())
            st.rerun()

    c3, c4 = st.columns(2, gap="small")
    with c3:
        paused = bool(get_mobile_live_status().get("status", {}).get("manual_alert_pause"))
        label = "Resume Alerts" if paused else "Pause Alerts"
        callback = request_resume_alerts if paused else request_pause_alerts
        if st.button(label, use_container_width=True, disabled=pause_busy):
            if _desktop_control_unavailable(runtime):
                return
            _handle_control_result(callback())
            st.rerun()
    with c4:
        if st.button("More Actions", use_container_width=True):
            _set_page("CONTROL")


def _render_live_page() -> None:
    live = get_mobile_live_status()
    runtime = get_mobile_runtime_status()
    active_alerts = get_mobile_active_alerts()
    history = get_mobile_alert_history(limit=3)

    _render_market_snapshot(live)
    _render_kpi_strip(live)

    st.markdown("<div class='section-shell'>", unsafe_allow_html=True)
    head_left, head_right = st.columns([3.2, 1.2])
    with head_left:
        st.markdown("<div class='section-title'>Active Live Alerts</div>", unsafe_allow_html=True)
    with head_right:
        if active_alerts and st.button("View All", key="live_view_all_alerts", use_container_width=True):
            _set_page("ALERTS")
    if active_alerts:
        _render_alert_card(active_alerts[0], details_key="live_primary", show_actions=True)
        if len(active_alerts) > 1:
            st.info(f"+{len(active_alerts) - 1} more active alert(s). Open ALERTS for the full list.")
        else:
            st.caption("No more active alerts.")
    else:
        st.info("No active alerts in the desktop engine snapshot.")
    st.markdown("</div>", unsafe_allow_html=True)

    st.markdown("<div class='section-title'>Today's Alert History</div>", unsafe_allow_html=True)
    if history:
        for item in history[:2]:
            _render_history_row(item)
    else:
        st.info("No closed alerts recorded for today.")

    _render_quick_actions(get_mobile_control_status(), runtime)


def _render_alerts_page() -> None:
    active_alerts = get_mobile_active_alerts()
    history = get_mobile_alert_history(limit=20)

    st.markdown("<div class='section-title'>Active Alerts</div>", unsafe_allow_html=True)
    if active_alerts:
        for idx, alert in enumerate(active_alerts, start=1):
            _render_alert_card(alert, details_key=f"alerts_{idx}", show_actions=True)
    else:
        st.info("No active alerts in the desktop engine snapshot.")

    st.markdown("<div class='section-title'>Today's Alert History</div>", unsafe_allow_html=True)
    if history:
        for item in history:
            _render_history_row(item)
    else:
        st.info("No closed alerts recorded for today.")


def _render_guardian_page() -> None:
    guardian = get_mobile_guardian_state()
    active_alerts = {str(item.get("contract")): item for item in get_mobile_active_alerts()}

    summary_cards = [
        _metric_card_html("Guardian", str(guardian.get("status", "UNKNOWN")), f"{_safe_int(guardian.get('active_count', 0))} protected trade(s)", tone=_status_tone(guardian.get("status", ""))),
        _metric_card_html("Watchdog", "RUNNING" if guardian.get("watchdog_running") else "STOPPED", f"Restarts: {_safe_int(guardian.get('watchdog_restarts', 0))}", tone="tone-good" if guardian.get("watchdog_running") else "tone-bad"),
        _metric_card_html("Last Check", _fmt_age(guardian.get("cycle_age_seconds"), compact=True), "Desktop published guardian cycle age"),
    ]
    _render_html_grid(summary_cards)

    items = guardian.get("items", [])
    if not items:
        st.info("No active Guardian-managed trade state is currently published.")
        return

    focus_contract = st.session_state.get("mobile_focus_contract", "")
    if focus_contract:
        items = sorted(items, key=lambda item: str(item.get("contract", "")) != focus_contract)

    for item in items:
        contract = str(item.get("contract", "UNKNOWN") or "UNKNOWN")
        linked_alert = active_alerts.get(contract, {})
        detail_cards = [
            ("Action", str(item.get("action", "UNKNOWN") or "UNKNOWN")),
            ("Live Price", _fmt_inr(item.get("live_price", 0.0))),
            ("P&L %", _fmt_pct(item.get("pnl_pct", 0.0))),
            ("Health", f"{item.get('health', 'N/A')}/100"),
            ("Survival", f"{item.get('survival', 'N/A')}/100"),
            ("Runtime", f"{item.get('runtime_min', 0)} min"),
            ("Checks", str(_safe_int(item.get("checks", 0)))),
            ("Price Source", str(linked_alert.get("price_source", "UNKNOWN") or "UNKNOWN")),
            ("Authority", str(item.get("effective_authority_mode", item.get("configured_authority_mode", "ADVISORY")) or "ADVISORY")),
            ("Auth State", str(item.get("authority_state", "UNKNOWN") or "UNKNOWN")),
            ("Risk Score", str(_safe_int(item.get("authority_risk_score", 0)))),
            ("Shadow", "ON" if item.get("authority_shadow_mode") else "OFF"),
        ]
        detail_html = "".join(
            "<div class='alert-mini-item'>"
            f"<div class='mini-item-label'>{escape(label)}</div>"
            f"<div class='mini-item-value'>{escape(value)}</div>"
            "</div>"
            for label, value in detail_cards
        )
        st.markdown(
            (
                "<div class='alert-shell'>"
                f"<div class='alert-contract'>{escape(contract)}</div>"
                f"<div class='alert-meta'>{escape(str(item.get('decay_label', 'Healthy')))} • Running: {'YES' if item.get('running') else 'NO'}</div>"
                f"<div class='alert-mini-grid'>{detail_html}</div>"
                "</div>"
            ),
            unsafe_allow_html=True,
        )


def _render_pnl_page() -> None:
    pnl = get_mobile_pnl_summary()
    cards = [
        _metric_card_html("Today P&L", _fmt_inr(pnl.get("total_inr", 0.0), signed=True, compact=True), "Combined realized + unrealized", tone="tone-good" if _safe_float(pnl.get("total_inr", 0.0)) >= 0 else "tone-bad", large=True),
        _metric_card_html("Realized", _fmt_inr(pnl.get("realized_inr", 0.0), signed=True, compact=True), "Closed trades"),
        _metric_card_html("Unrealized", _fmt_inr(pnl.get("unrealized_inr", 0.0), signed=True, compact=True), "Open trade MTM"),
        _metric_card_html("Trades", str(_safe_int(pnl.get("trade_count", 0))), f"Wins {_safe_int(pnl.get('wins', 0))} • Losses {_safe_int(pnl.get('losses', 0))}"),
        _metric_card_html("Win Rate", f"{_safe_float(pnl.get('win_rate', 0.0)):.1f}%" if pnl.get("win_rate") is not None else "N/A", f"Active: {_safe_int(pnl.get('active_positions', 0))}"),
    ]
    _render_html_grid(cards, status_grid=True)

    st.markdown("<div class='section-title'>Trade History</div>", unsafe_allow_html=True)
    history = pnl.get("history", []) or []
    if history:
        for item in history:
            _render_history_row(item)
    else:
        st.info("No trade history available for today's P&L view.")


def _render_health_page() -> None:
    health = get_mobile_system_health()
    strategy = get_mobile_strategy_health_summary()
    runtime = get_mobile_runtime_status()
    logs = get_recent_api_log_lines(20)

    status = health.get("status", {})
    system = health.get("system_health", {})
    authority = health.get("authority", {}) or {}
    market_cache = system.get("market_cache", {})
    runtime_state = runtime.get("runtime_state", {})
    cards = [
        _metric_card_html("Broker", str(status.get("broker", "UNKNOWN")), str(status.get("broker_message", "") or "N/A"), tone=_status_tone(status.get("broker", ""))),
        _metric_card_html("WebSocket", str(status.get("websocket", "UNKNOWN")), f"Refresh {_fmt_latency_ms(market_cache.get('refresh_latency_ms'))}", tone=_status_tone(status.get("websocket", ""))),
        _metric_card_html("Market Data", str(status.get("market_data", "UNKNOWN")), f"Cache {_fmt_age(market_cache.get('cache_age_seconds'), compact=True)}", tone=_status_tone(status.get("market_data", ""))),
        _metric_card_html("Breaker", str(status.get("circuit_breaker", "UNKNOWN")), "Desktop circuit safety state", tone=_status_tone(status.get("circuit_breaker", ""))),
        _metric_card_html("Guardian", str(status.get("guardian", "UNKNOWN")), f"Recent errors: {_safe_int(system.get('errors', {}).get('recent_error_count', 0))}", tone=_status_tone(status.get("guardian", ""))),
        _metric_card_html("Strategy Engine", str(status.get("strategy_engine", "UNKNOWN")), f"Cycle {_fmt_age(strategy.get('cycle_age_seconds'), compact=True)}", tone="tone-good" if _safe_int(strategy.get("healthy", 0)) > 0 else "tone-warn"),
    ]
    _render_html_grid(cards)

    authority_decision = authority.get("decision", {}) or authority.get("last_global_decision", {}) or {}
    authority_portfolio = authority.get("portfolio", {}) or {}
    _entry_gate = str(authority_decision.get("entry_gate", "N/A") or "N/A")
    _entry_gate_compact = {
        "ALLOW_NEW_ALERTS": "ALLOW",
        "CAUTION_NEW_ALERTS": "CAUTION",
        "BLOCK_NEW_ALERTS": "BLOCK",
    }.get(_entry_gate, _entry_gate)
    _recovery_text = str(authority_decision.get("recovery_reason") or authority_decision.get("state_reason") or authority_decision.get("transition") or "NORMAL")
    authority_cards = [
        _metric_card_html("Authority Mode", str(authority.get("mode", authority.get("global_mode", "SELECTIVE"))), "Desktop global authority setting", tone="tone-neutral"),
        _metric_card_html("Authority State", str(authority.get("state", authority.get("global_state", "NORMAL"))), f"Shadow {'ON' if authority.get('shadow_mode') else 'OFF'}", tone=_status_tone(authority.get("state", authority.get("global_state", "")))),
        _metric_card_html("Portfolio Risk", str(authority_decision.get("portfolio_risk_score", "N/A")), f"Gate {_entry_gate_compact}"),
        _metric_card_html("System Risk", str(authority_decision.get("system_risk_score", "N/A")), str(authority_decision.get("entry_gate_reason") or "Published by desktop supervisor")),
        _metric_card_html("Shadow Action", str(authority_decision.get("actual_action", "NONE")), str(authority_decision.get("would_action") or authority_decision.get("would_reason") or "No portfolio action queued"), tone="tone-neutral"),
        _metric_card_html("Recovery", _recovery_text, f"Weakest {authority_decision.get('weakest_trade_id', '-') or '-'}", tone=_status_tone(authority.get("state", authority.get("global_state", "")))),
    ]
    _render_html_grid(authority_cards, status_grid=True)

    authority_portfolio_cards = [
        _metric_card_html("Daily P&L", _fmt_inr(authority_portfolio.get("daily_pnl", 0.0), signed=True, compact=True), f"Drawdown {_fmt_inr(authority_portfolio.get('daily_drawdown', 0.0), signed=False, compact=True)} ({authority_portfolio.get('daily_drawdown_pct', 0)}%)"),
        _metric_card_html("Exposure", _fmt_inr(authority_portfolio.get("gross_exposure", 0.0), signed=False, compact=True), f"RiskCap {_fmt_inr(authority_portfolio.get('capital_at_risk', 0.0), signed=False, compact=True)}"),
        _metric_card_html("CE / PE", f"{_safe_int(authority_portfolio.get('ce_exposure', 0))} / {_safe_int(authority_portfolio.get('pe_exposure', 0))}", f"DirConc {_safe_int(authority_portfolio.get('directional_concentration_score', 0))}"),
        _metric_card_html("Strategy Conc", str(_safe_int(authority_portfolio.get("strategy_concentration_score", 0))), f"Weak {_safe_int(authority_portfolio.get('weak_guardian_count', 0))} • Strong {_safe_int(authority_portfolio.get('strong_guardian_count', 0))}"),
        _metric_card_html("Weakest Trade", str(authority_decision.get("weakest_trade_id", "-") or "-"), f"Strongest {authority_decision.get('strongest_trade_id', '-') or '-'}"),
        _metric_card_html("Stale Prices", str(_safe_int(authority_portfolio.get("stale_price_trade_count", 0))), f"Open {_safe_int(authority_portfolio.get('total_open_positions', 0))}"),
    ]
    _render_html_grid(authority_portfolio_cards, status_grid=True)

    metrics = [
        ("Cache Age", _fmt_age(market_cache.get("cache_age_seconds"), compact=True)),
        ("Refresh", _fmt_latency_ms(market_cache.get("refresh_latency_ms"))),
        ("Cycle Age", _fmt_age(strategy.get("cycle_age_seconds"), compact=True)),
        ("Runtime", f"{_safe_float(strategy.get('cycle_runtime_ms', 0.0)):.0f} ms"),
        ("Last Start", _fmt_time(runtime_state.get("last_start_time"))),
    ]
    metric_html = "".join(
        f"<div class='kpi-item'><div class='kpi-label'>{escape(label)}</div><div class='kpi-value'>{escape(value)}</div></div>"
        for label, value in metrics
    )
    st.markdown(f"<div class='kpi-strip'>{metric_html}</div>", unsafe_allow_html=True)

    st.markdown("<div class='section-title'>Strategy Summary</div>", unsafe_allow_html=True)
    items = strategy.get("items", []) or []
    if items:
        html = "".join(
            (
                "<div class='health-card'>"
                f"<div class='health-name'>{escape(str(item.get('strategy', 'UNKNOWN')))}</div>"
                f"<div class='health-line'>State {escape(str(item.get('status', 'UNKNOWN')))} • Input {escape(str(item.get('input_health', 'UNKNOWN')))}</div>"
                f"<div class='health-line'>Execution {escape(str(item.get('execution_health', 'UNKNOWN')))} • Setup {escape(str(item.get('setup_progress', 0)))}%</div>"
                f"<div class='health-line'>{escape(str(item.get('signal', '') or item.get('action', '')))}</div>"
                "</div>"
            )
            for item in items
        )
        st.markdown(f"<div class='micro-grid'>{html}</div>", unsafe_allow_html=True)
    else:
        st.info("No strategy snapshot has been published yet.")

    with st.expander("Recent API Log", expanded=False):
        if logs:
            st.code("\n".join(logs), language="text")
        else:
            st.info("No api.log lines available yet.")


def _render_control_page() -> None:
    control_status = get_mobile_control_status()
    requests = control_status.get("requests", [])
    runtime = get_mobile_runtime_status()
    desktop_health = _desktop_runtime_health(runtime)
    desktop_running = desktop_health["running"]
    sync_busy = desktop_running and _request_active(requests, "RECOVER_FEED")
    broker_busy = desktop_running and _request_active(requests, "BROKER_RECONNECT")
    ws_busy = desktop_running and _request_active(requests, "WEBSOCKET_RESTART")
    pause_busy = desktop_running and (_request_active(requests, "PAUSE_ALERTS") or _request_active(requests, "RESUME_ALERTS"))
    refresh_busy = desktop_running and _request_active(requests, "REFRESH_MOBILE_STATUS")
    live = get_mobile_live_status()
    paused = bool(live.get("status", {}).get("manual_alert_pause"))
    if not desktop_running:
        st.warning(desktop_health["message"])

    st.markdown("<div class='section-title'>Data Recovery</div>", unsafe_allow_html=True)
    st.caption("Desktop remains the only executor. Mobile only queues control requests.")
    if st.button("SYNC DATA", use_container_width=True, type="primary", disabled=sync_busy):
        if _desktop_control_unavailable(runtime):
            return
        _handle_control_result(request_feed_recovery("NIFTY 50", "5m"))
        st.rerun()
    st.markdown("<div class='helper-note'>Refreshes candles, cache, and desktop recovery state through the desktop Sync Feed executor.</div>", unsafe_allow_html=True)

    st.markdown("<div class='section-title'>Connection</div>", unsafe_allow_html=True)
    c1, c2 = st.columns(2, gap="small")
    with c1:
        if st.button("Broker Reconnect", use_container_width=True, disabled=broker_busy):
            if _desktop_control_unavailable(runtime):
                return
            _handle_control_result(request_broker_reconnect())
            st.rerun()
    with c2:
        if st.button("WebSocket Restart", use_container_width=True, disabled=ws_busy):
            if _desktop_control_unavailable(runtime):
                return
            _handle_control_result(request_websocket_restart())
            st.rerun()

    st.markdown("<div class='section-title'>Alert Control</div>", unsafe_allow_html=True)
    a1, a2 = st.columns(2, gap="small")
    with a1:
        if st.button("Pause New Alerts", use_container_width=True, disabled=pause_busy or paused):
            if _desktop_control_unavailable(runtime):
                return
            _handle_control_result(request_pause_alerts())
            st.rerun()
    with a2:
        if st.button("Resume New Alerts", use_container_width=True, disabled=pause_busy or not paused):
            if _desktop_control_unavailable(runtime):
                return
            _handle_control_result(request_resume_alerts())
            st.rerun()

    st.markdown("<div class='section-title'>Status</div>", unsafe_allow_html=True)
    latest = requests[0] if requests else None
    if latest:
        summary_cards = [
            _metric_card_html("Last Request", str(latest.get("request_type", "UNKNOWN")), _fmt_time(latest.get("requested_at")), tone="tone-neutral"),
            _metric_card_html("State", str(latest.get("status", "UNKNOWN")), str(latest.get("result") or latest.get("result_message") or latest.get("error") or "Awaiting desktop engine"), tone=_status_tone(latest.get("status", ""))),
            _metric_card_html("Started", _fmt_time(latest.get("started_at")), "Desktop picked up the request"),
            _metric_card_html("Completed", _fmt_time(latest.get("completed_at")), "Final lifecycle timestamp"),
        ]
        _render_html_grid(summary_cards)
    else:
        st.info("No control requests have been queued yet.")

    if st.button("Refresh Mobile Status", use_container_width=True, disabled=refresh_busy):
        if _desktop_control_unavailable(runtime):
            return
        _handle_control_result(request_refresh_mobile_status())
        st.rerun()

    if requests:
        with st.expander("Recent Control Requests", expanded=False):
            for item in requests[:10]:
                request_type = str(item.get("request_type", "UNKNOWN"))
                status = str(item.get("status", "UNKNOWN"))
                note = str(item.get("result") or item.get("result_message") or item.get("error") or "").strip()
                st.markdown(
                    f"{_status_pill(request_type, status)}<div class='helper-note'>{escape(_fmt_time(item.get('requested_at')))} • {escape(note or 'No desktop note yet.')}</div>",
                    unsafe_allow_html=True,
                )


def _render_shell() -> None:
    live = get_mobile_live_status()
    runtime = get_mobile_runtime_status()

    st.markdown("<div class='mobile-shell'>", unsafe_allow_html=True)
    _render_header(live, runtime)
    _render_status_cards(live)
    current_page = _render_nav()

    if current_page == "LIVE":
        _render_live_page()
    elif current_page == "ALERTS":
        _render_alerts_page()
    elif current_page == "GUARDIAN":
        _render_guardian_page()
    elif current_page == "P&L":
        _render_pnl_page()
    elif current_page == "HEALTH":
        _render_health_page()
    elif current_page == "CONTROL":
        _render_control_page()

    st.markdown(
        "<div class='sticky-note'>All monitoring data is read from the shared desktop runtime. "
        "This mobile dashboard never starts broker, WebSocket, Strategy Engine, Guardian, or alert-generation logic.</div>",
        unsafe_allow_html=True,
    )
    st.markdown("</div>", unsafe_allow_html=True)


if not _auth_guard():
    st.stop()


if "mobile_page" not in st.session_state:
    st.session_state["mobile_page"] = "LIVE"


@st.fragment(run_every=4)
def _render_dashboard_fragment() -> None:
    _render_shell()


_render_dashboard_fragment()
