from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DASHBOARD = ROOT / "dashboard.py"


class _StreamlitStub:
    session_state: dict = {}


def _assert(name: str, condition: bool, detail: str = "") -> None:
    if not condition:
        raise AssertionError(f"{name} failed: {detail}")
    print(f"PASS: {name}")


def _load_dashboard_helpers() -> dict:
    source = DASHBOARD.read_text(encoding="utf-8")
    tree = ast.parse(source)
    wanted = {
        "_safe_float",
        "_coerce_dt",
        "_configured_reentry_cooldown_mins",
        "_enter_cooldown",
        "_cooldown_status",
        "_in_cooldown",
    }
    ns = {
        "datetime": datetime,
        "timedelta": timedelta,
        "st": _StreamlitStub,
        "_log": lambda *_args, **_kwargs: None,
        "_TRADE_COOLDOWN": {},
        "_TRADE_COOLDOWN_CLOSED_AT": {},
    }
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in wanted:
            mod = ast.Module(body=[node], type_ignores=[])
            ast.fix_missing_locations(mod)
            exec(compile(mod, str(DASHBOARD), "exec"), ns)
    return ns


def test_volume_ratio_display_safety() -> None:
    ns = _load_dashboard_helpers()
    safe_float = ns["_safe_float"]

    def fmt(value) -> str:
        return f"{safe_float(value, 0.0):.1f}x"

    _assert("volume ratio none safe", fmt(None) == "0.0x")
    _assert("volume ratio missing safe", fmt("") == "0.0x")
    _assert("volume ratio numeric string rounds", fmt("1.75") == "1.8x")
    _assert("volume ratio invalid safe", fmt("bad") == "0.0x")


def test_cooldown_configuration_and_math() -> None:
    ns = _load_dashboard_helpers()
    status = ns["_cooldown_status"]
    cooldowns = ns["_TRADE_COOLDOWN"]
    closed_at = ns["_TRADE_COOLDOWN_CLOSED_AT"]
    _StreamlitStub.session_state = {"_reentry_cooldown_mins": 5}

    now = datetime.now()
    contract = "TY14JUL2624150PE"
    closed_at[contract] = now - timedelta(seconds=299)
    cooldowns[contract] = closed_at[contract] + timedelta(minutes=5)
    at_459 = status(contract)
    _assert("5m cooldown blocks at 4m59s", at_459["blocked"], str(at_459))
    _assert("remaining never exceeds configured", at_459["remaining_seconds"] <= 5 * 60, str(at_459))

    closed_at[contract] = datetime.now() - timedelta(seconds=300.1)
    cooldowns[contract] = closed_at[contract] + timedelta(minutes=5)
    at_500 = status(contract)
    _assert("5m cooldown eligible at 5m00s", not at_500["blocked"], str(at_500))

    _StreamlitStub.session_state = {"_reentry_cooldown_mins": 2}
    closed_at[contract] = datetime.now() - timedelta(seconds=120.1)
    cooldowns[contract] = closed_at[contract] + timedelta(minutes=2)
    at_200 = status(contract)
    _assert("2m cooldown eligible at 2m00s", not at_200["blocked"], str(at_200))

    _StreamlitStub.session_state = {"_reentry_cooldown_mins": 5}
    legacy = "TY14JUL2624200PE"
    cooldowns[legacy] = datetime.now() + timedelta(minutes=46)
    closed_at.pop(legacy, None)
    legacy_status = status(legacy)
    _assert("legacy 46m cooldown cleared", not legacy_status["blocked"], str(legacy_status))


def test_static_cooldown_wiring() -> None:
    source = DASHBOARD.read_text(encoding="utf-8")
    _assert("slider minimum is 2", "min_value=2" in source)
    _assert("slider maximum is 10", "max_value=10" in source)
    _assert("slider step is 1", "step=1" in source)
    _assert("slider default helper is 5", "def _configured_reentry_cooldown_mins(default: int = 5)" in source)
    _assert("no manual 60m cooldown", "cooldown_minutes=60" not in source)
    _assert("no force 999m cooldown", "cooldown_minutes=999" not in source)
    _assert("no old cooldown rejection text", "remaining after last close" not in source)
    _assert("index signal uses configured cooldown", "_idx_cd    = _configured_reentry_cooldown_mins() * 60" in source)
    _assert("duplicate open alert guard retained", "contract in st.session_state.open_live_alerts" in source)
    _assert("normal gates remain after cooldown", source.find("_cooldown_status(contract)") < source.find("_enforce_global_entry_gate("))


if __name__ == "__main__":
    test_volume_ratio_display_safety()
    test_cooldown_configuration_and_math()
    test_static_cooldown_wiring()
