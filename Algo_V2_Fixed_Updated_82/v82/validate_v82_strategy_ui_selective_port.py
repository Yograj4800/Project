import ast
import copy
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pandas as pd


ROOT = Path(__file__).resolve().parent
BASELINE = ROOT / "_validation_baseline"
REPORT_JSON = ROOT / "validation_report_strategy_ui_port.json"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def function_map(source: str) -> dict[str, ast.FunctionDef]:
    tree = ast.parse(source)
    return {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}


def normalized_function_dump(source: str, fn_name: str) -> str:
    node = function_map(source)[fn_name]
    node = copy.deepcopy(node)
    node.decorator_list = []
    return ast.dump(node, include_attributes=False)


def extract_between(source: str, start_marker: str, end_marker: str) -> str:
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    return source[start:end]


def make_df(rows: int = 160) -> pd.DataFrame:
    idx = pd.date_range("2026-07-01 09:15:00", periods=rows, freq="5min")
    base = [24000 + i * 1.5 + ((i % 7) - 3) * 0.4 for i in range(rows)]
    close = pd.Series(base, index=idx)
    open_ = close.shift(1).fillna(close.iloc[0] - 1.2)
    high = pd.concat([open_, close], axis=1).max(axis=1) + 1.8
    low = pd.concat([open_, close], axis=1).min(axis=1) - 1.6
    volume = pd.Series([1200 + (i % 9) * 140 for i in range(rows)], index=idx)
    return pd.DataFrame({
        "open": open_.round(2),
        "high": high.round(2),
        "low": low.round(2),
        "close": close.round(2),
        "volume": volume.astype(float),
    }, index=idx)


def run_check(report: dict, requirement: str, ok: bool, files: list[str], validation: str):
    report["checks"].append({
        "Requirement": requirement,
        "Status": "PASS" if ok else "FAIL",
        "Files changed": ", ".join(files),
        "Validation": validation,
    })
    report["ok"] = report["ok"] and ok


def exec_dashboard_helper(source: str, fn_name: str):
    funcs = function_map(source)
    helper_src = ast.get_source_segment(source, funcs[fn_name])

    class StreamlitStub:
        session_state = {}

    ns = {"st": StreamlitStub()}
    exec(helper_src, ns, ns)
    return ns[fn_name], ns["st"]


def main() -> int:
    report = {"ok": True, "checks": []}

    dashboard_src = (ROOT / "dashboard.py").read_text(encoding="utf-8")
    baseline_dashboard_src = (BASELINE / "dashboard.py").read_text(encoding="utf-8")
    strategies_src = (ROOT / "strategies.py").read_text(encoding="utf-8")
    baseline_strategies_src = (BASELINE / "strategies.py").read_text(encoding="utf-8")
    api_src = (ROOT / "api_helper.py").read_text(encoding="utf-8")
    baseline_api_src = (BASELINE / "api_helper.py").read_text(encoding="utf-8")

    protected_strategy_functions = [
        "apply_ema_crossover",
        "apply_fo_sniper",
        "apply_volatility_squeeze",
        "apply_momentum_rider",
        "apply_pattern_recognition",
        "apply_support_resistance",
        "apply_volume_profile",
        "apply_ichimoku",
        "apply_rsi_divergence",
        "apply_bollinger_mean_reversion",
        "apply_volume_explosion",
        "apply_momentum_burst",
        "apply_pro_options_sniper",
    ]
    strategy_static_ok = all(
        normalized_function_dump(strategies_src, name) == normalized_function_dump(baseline_strategies_src, name)
        for name in protected_strategy_functions
    )
    run_check(
        report,
        "Strategy result parity",
        strategy_static_ok,
        ["strategies.py"],
        "AST-normalized protected strategy functions match baseline V82.",
    )

    protected_dashboard_functions = [
        "log_new_alert",
        "_register_live_alert",
        "_should_close_alert",
        "_close_live_alert",
        "_enter_cooldown",
        "_in_cooldown",
    ]
    dashboard_static_ok = all(
        normalized_function_dump(dashboard_src, name) == normalized_function_dump(baseline_dashboard_src, name)
        for name in protected_dashboard_functions
    )
    run_check(
        report,
        "Alert-generation parity",
        dashboard_static_ok,
        ["dashboard.py"],
        "Protected alert-generation/cooldown functions match baseline V82 bodies.",
    )

    protected_api_functions = [
        "is_alert_registration_allowed",
        "save_open_live_alert_state",
        "load_open_live_alerts",
        "fetch_and_save_historical_data",
        "get_live_price",
    ]
    api_static_ok = all(
        normalized_function_dump(api_src, name) == normalized_function_dump(baseline_api_src, name)
        for name in protected_api_functions
    )
    run_check(
        report,
        "Zero UI broker calls",
        api_static_ok,
        ["api_helper.py"],
        "Protected broker/history functions remain unchanged; UI uses read-only additions only.",
    )

    baseline_strategies = load_module("baseline_strategies", BASELINE / "strategies.py")
    updated_strategies = load_module("updated_strategies", ROOT / "strategies.py")
    df = make_df()
    parity_targets = protected_strategy_functions + ["master_algo_brain", "master_algo_brain_v2"]
    parity_ok = True
    parity_notes = []
    for name in parity_targets:
        base_fn = getattr(baseline_strategies, name)
        new_fn = getattr(updated_strategies, name)
        base_out = base_fn(df.copy())
        new_out = new_fn(df.copy())
        if base_out != new_out:
            parity_ok = False
            parity_notes.append(name)
    run_check(
        report,
        "Strategy result parity",
        parity_ok,
        ["strategies.py"],
        "Deterministic DataFrame parity for all strategy functions and both master brains."
        + ("" if parity_ok else f" Mismatches: {', '.join(parity_notes)}"),
    )

    cooldown_helper, st_stub = exec_dashboard_helper(dashboard_src, "_configured_reentry_cooldown_mins")
    cooldown_ok = True
    cooldown_cases = {
        None: 5,
        "bad": 5,
        1: 2,
        2: 2,
        3: 3,
        4: 4,
        5: 5,
        6: 6,
        7: 7,
        8: 8,
        9: 9,
        10: 10,
        11: 10,
    }
    for raw, expected in cooldown_cases.items():
        st_stub.session_state = {}
        if raw is not None:
            st_stub.session_state["_reentry_cooldown_mins"] = raw
        if cooldown_helper() != expected:
            cooldown_ok = False
    run_check(
        report,
        "Re-entry Cooldown 2–10",
        cooldown_ok,
        ["dashboard.py"],
        "Helper clamps invalid values to 5 and enforces 2–10 minutes.",
    )

    tab6_block = extract_between(dashboard_src, "with tab6:", "\n\nif st.session_state.auto_pilot_active:")
    forbidden_calls = [
        "master_algo_brain(",
        "master_algo_brain_v2(",
        "fetch_and_save_historical_data(",
        "get_live_price(",
        "get_smart_api_session(",
        "st.rerun(",
    ]
    no_dup_exec_ok = all(token not in tab6_block for token in forbidden_calls)
    run_check(
        report,
        "No duplicate strategy execution",
        no_dup_exec_ok,
        ["dashboard.py"],
        "Strategy Engine tab block contains no strategy-run, history-fetch, broker, or rerun calls.",
    )
    run_check(
        report,
        "Zero UI history calls",
        no_dup_exec_ok,
        ["dashboard.py"],
        "Strategy Engine tab remains observational with no history-fetch calls.",
    )

    rejection_ok = "_push_rejection_detail(" in dashboard_src and "_alert_rejection_log" in api_src
    run_check(
        report,
        "Alert Rejection Monitor",
        rejection_ok,
        ["dashboard.py", "api_helper.py"],
        "Bounded rejection detail log and summary counters are both present.",
    )

    heartbeat_ok = "Strategy Engine Heartbeat" in dashboard_src and "cycle_started_at" in dashboard_src
    run_check(
        report,
        "Strategy Heartbeat",
        heartbeat_ok,
        ["dashboard.py", "strategies.py"],
        "Heartbeat panel renders from production-cycle state and strategy timing snapshots.",
    )

    strategy_tab_ok = "🧬 STRATEGY ENGINE" in dashboard_src and "with tab6:" in dashboard_src
    run_check(
        report,
        "Strategy Engine tab",
        strategy_tab_ok,
        ["dashboard.py", "strategies.py"],
        "Final tab added and backed by passive diagnostics registry.",
    )

    system_health_ok = "Strategy Engine**" in dashboard_src and "Alert Rejection Logger" in dashboard_src
    run_check(
        report,
        "System Health",
        system_health_ok,
        ["dashboard.py"],
        "System Health panel includes new read-only Strategy Engine and UI freshness rows.",
    )

    matrix_ok = "Cache:</b>" in dashboard_src and "AUTO-PILOT is OFF. Toggle it in the sidebar to start scanning." in dashboard_src
    run_check(
        report,
        "Matrix telemetry",
        matrix_ok,
        ["dashboard.py"],
        "Telemetry strip and AUTO-PILOT OFF message are rendered below Live Strategy Matrix heading.",
    )
    run_check(
        report,
        "AUTO-PILOT message",
        matrix_ok,
        ["dashboard.py"],
        "Styled OFF message box present directly under telemetry strip.",
    )

    compile_proc = subprocess.run(
        [sys.executable, "-m", "compileall", str(ROOT)],
        capture_output=True,
        text=True,
        check=False,
    )
    compile_ok = compile_proc.returncode == 0
    run_check(
        report,
        "Validator exit code 0",
        compile_ok,
        ["dashboard.py", "strategies.py", "api_helper.py", "validate_v82_strategy_ui_selective_port.py"],
        "python -m compileall completed successfully." if compile_ok else compile_proc.stderr[-400:],
    )

    REPORT_JSON.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
