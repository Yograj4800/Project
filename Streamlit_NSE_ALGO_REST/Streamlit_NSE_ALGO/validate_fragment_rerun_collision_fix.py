from __future__ import annotations

import ast
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent
DASHBOARD_PATH = PROJECT_ROOT / "dashboard.py"
EXPECTED_TIMED_FRAGMENTS = {
    "_live_ticker_bar",
    "_render_alert_log_fragment",
    "_signal_banner_fragment",
    "_premium_box_fragment",
    "_portfolio_mtm_fragment",
    "_atm_radar_fragment",
}
PROHIBITED_FRAGMENT_FLAGS = {
    "_engine_heartbeat_trigger",
    "_near_threshold_trigger",
    "_should_rerun",
}
PROHIBITED_FRAGMENT_CALLS = {
    "st.rerun",
    "st.experimental_rerun",
    "_safe_rerun",
}


def _attr_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _attr_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return None


def _literal_key(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _session_state_key(node: ast.AST) -> str | None:
    if isinstance(node, ast.Subscript):
        base = _attr_name(node.value)
        if base == "st.session_state":
            return _literal_key(node.slice)
    if isinstance(node, ast.Attribute):
        base = _attr_name(node.value)
        if base == "st.session_state":
            return node.attr
    return None


def _decorator_has_run_every(dec: ast.AST) -> bool:
    if not isinstance(dec, ast.Call):
        return False
    if _attr_name(dec.func) != "st.fragment":
        return False
    return any(kw.arg == "run_every" for kw in dec.keywords if kw.arg)


class FragmentVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.timed_fragments: dict[str, ast.FunctionDef] = {}
        self.fragment_assignments: dict[str, set[str]] = {}
        self.fragment_calls: dict[str, set[str]] = {}

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if any(_decorator_has_run_every(dec) for dec in node.decorator_list):
            self.timed_fragments[node.name] = node
            assignments: set[str] = set()
            calls: set[str] = set()
            for inner in ast.walk(node):
                if isinstance(inner, ast.Assign):
                    for target in inner.targets:
                        key = _session_state_key(target)
                        if key:
                            assignments.add(key)
                elif isinstance(inner, ast.AnnAssign):
                    key = _session_state_key(inner.target)
                    if key:
                        assignments.add(key)
                elif isinstance(inner, ast.Call):
                    name = _attr_name(inner.func)
                    if name:
                        calls.add(name)
            self.fragment_assignments[node.name] = assignments
            self.fragment_calls[node.name] = calls
        self.generic_visit(node)


def _contains_boolean_pop_check(tree: ast.AST, key: str) -> bool:
    target = f'st.session_state.pop("{key}"'
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            try:
                test_src = ast.unparse(node.test)
            except Exception:
                test_src = ""
            if target in test_src:
                return True
    return False


def _get_controller_try(tree: ast.AST) -> ast.Try | None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            for child in node.body:
                if isinstance(child, ast.Assign):
                    if any(
                        isinstance(target, ast.Name) and target.id == "_last_cache_count"
                        for target in child.targets
                    ):
                        return node
    return None


def _assigns_should_rerun_true(nodes: list[ast.stmt]) -> bool:
    for node in nodes:
        for inner in ast.walk(node):
            if isinstance(inner, ast.Assign):
                if any(isinstance(target, ast.Name) and target.id == "_should_rerun" for target in inner.targets):
                    if isinstance(inner.value, ast.Constant) and inner.value.value is True:
                        return True
    return False


def _is_elapsed_or_heartbeat_test(node: ast.AST) -> bool:
    try:
        text = ast.unparse(node)
    except Exception:
        return False
    markers = (
        ".time(",
        "time.time(",
        "heartbeat",
        "_last_near_rerun_ts",
        "_near",
        "seconds",
    )
    return any(marker in text for marker in markers)


def main() -> int:
    source = DASHBOARD_PATH.read_text(encoding="utf-8", errors="replace")
    tree = ast.parse(source, filename=str(DASHBOARD_PATH))
    visitor = FragmentVisitor()
    visitor.visit(tree)

    errors: list[str] = []

    missing = sorted(EXPECTED_TIMED_FRAGMENTS - set(visitor.timed_fragments))
    if missing:
        errors.append(f"Missing timed fragments: {', '.join(missing)}")

    for name, assignments in visitor.fragment_assignments.items():
        bad_flags = sorted(assignments & PROHIBITED_FRAGMENT_FLAGS)
        if bad_flags:
            errors.append(f"{name} assigns prohibited rerun flags: {', '.join(bad_flags)}")

    for name, calls in visitor.fragment_calls.items():
        bad_calls = sorted(calls & PROHIBITED_FRAGMENT_CALLS)
        if bad_calls:
            errors.append(f"{name} calls prohibited rerun APIs: {', '.join(bad_calls)}")

    if _contains_boolean_pop_check(tree, "_engine_heartbeat_trigger"):
        errors.append("Main rerun controller still consumes _engine_heartbeat_trigger.")
    if _contains_boolean_pop_check(tree, "_near_threshold_trigger"):
        errors.append("Main rerun controller still consumes _near_threshold_trigger.")
    controller_try = _get_controller_try(tree)
    if controller_try is None:
        errors.append("Could not locate the bottom rerun controller try-block.")
    else:
        controller_source = ast.unparse(controller_try)
        if "_last_near_rerun_ts" in controller_source:
            errors.append("Bottom rerun controller still references _last_near_rerun_ts.")
        for node in controller_try.body:
            if isinstance(node, ast.If) and _is_elapsed_or_heartbeat_test(node.test):
                if _assigns_should_rerun_true(node.body) or _assigns_should_rerun_true(node.orelse):
                    errors.append(
                        "Bottom rerun controller still promotes elapsed-time or heartbeat conditions into _should_rerun = True."
                    )
        for handler in controller_try.handlers:
            if handler.type is None or (
                isinstance(handler.type, ast.Name) and handler.type.id == "Exception"
            ):
                if _assigns_should_rerun_true(handler.body):
                    errors.append("Broad exception handler still defaults _should_rerun to True.")
        if "_should_rerun = True" in controller_source:
            errors.append("Bottom rerun controller still contains a direct '_should_rerun = True' assignment.")

    if errors:
        print("VALIDATION FAILED")
        for err in errors:
            print(f"- {err}")
        return 1

    print("VALIDATION PASSED")
    print(f"- Timed fragments checked: {len(visitor.timed_fragments)}")
    print("- No timed fragment assigns heartbeat/near-threshold rerun flags.")
    print("- No timed fragment calls st.rerun(), st.experimental_rerun(), or _safe_rerun().")
    print("- Main rerun controller no longer reruns on fragment heartbeat or near-threshold timer flags.")
    print("- Expected live fragments are still present.")
    print("- Unchanged status for unrelated files was not independently established by this validator.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
