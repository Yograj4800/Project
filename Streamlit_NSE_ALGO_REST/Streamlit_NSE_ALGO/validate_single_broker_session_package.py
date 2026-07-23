from __future__ import annotations

import ast
import hashlib
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DIST_ROOT = ROOT / "dist" / "NSE_AI_Trading_Terminal"
INTERNAL_ROOT = DIST_ROOT / "_internal"
EXE_PATH = DIST_ROOT / "NSE_AI_Trading_Terminal.exe"
SOURCE_API = ROOT / "api_helper.py"
BUNDLED_API = INTERNAL_ROOT / "api_helper.py"
SOURCE_DASHBOARD = ROOT / "dashboard.py"
BUNDLED_DASHBOARD = INTERNAL_ROOT / "dashboard.py"


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _function_text(source: str, name: str) -> str:
    module = ast.parse(source)
    for node in module.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(source, node) or ""
    raise AssertionError(f"Function {name} not found")


def _normalized_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").strip()


def _duplicate_candidates(name: str) -> list[Path]:
    matches = []
    for item in DIST_ROOT.rglob(name):
        if item.is_file():
            matches.append(item)
    return sorted(matches)


def test_source_and_package_files_exist() -> None:
    for path in (SOURCE_API, SOURCE_DASHBOARD, BUNDLED_API, BUNDLED_DASHBOARD):
        _assert(path.exists(), f"Required file missing: {path}")
    _assert(EXE_PATH.exists(), f"Packaged executable missing: {EXE_PATH}")


def test_bundled_api_contains_hardened_session_manager() -> None:
    bundled_source = _normalized_text(BUNDLED_API)
    for symbol in (
        "class _SessionManager",
        "def classify_broker_error",
        "def request_reauthentication",
        "def diagnose_reconnect",
        "def get_session_health",
        "def run_broker_connection_diagnostic",
    ):
        _assert(symbol in bundled_source, f"Bundled api_helper.py is missing required symbol: {symbol}")


def test_bundled_dashboard_connection_test_uses_shared_diagnostic() -> None:
    bundled_source = _normalized_text(BUNDLED_DASHBOARD)
    run_test_text = _function_text(bundled_source, "_run_connection_test")
    _assert("api_helper.run_broker_connection_diagnostic()" in run_test_text, "Bundled _run_connection_test() should call the shared diagnostic")
    _assert("SmartConnect(" not in run_test_text, "Bundled _run_connection_test() must not construct SmartConnect directly")
    _assert(".generateSession(" not in run_test_text, "Bundled _run_connection_test() must not call generateSession directly")
    _assert(".generateToken(" not in run_test_text, "Bundled _run_connection_test() must not call generateToken directly")


def test_bundled_mobile_reconnect_preserves_valid_auth() -> None:
    bundled_source = _normalized_text(BUNDLED_DASHBOARD)
    broker_reconnect_block = bundled_source.split('elif request_type == "BROKER_RECONNECT":', 1)[1].split('elif request_type == "WEBSOCKET_RESTART":', 1)[0]
    _assert('api_helper.force_reconnect(source="mobile", operation="BROKER_RECONNECT")' in broker_reconnect_block, "Bundled mobile reconnect should route through broker-session diagnosis")
    _assert("_SESSION.invalidate" not in broker_reconnect_block, "Bundled mobile reconnect must not directly invalidate auth")
    _assert("Broker session invalidated" not in broker_reconnect_block, "Bundled mobile reconnect must not claim success via invalidation alone")


def test_source_and_bundle_match() -> None:
    api_src_hash = _sha256(SOURCE_API)
    api_dist_hash = _sha256(BUNDLED_API)
    dash_src_hash = _sha256(SOURCE_DASHBOARD)
    dash_dist_hash = _sha256(BUNDLED_DASHBOARD)

    print(f"api_helper.py source sha256: {api_src_hash}")
    print(f"api_helper.py dist   sha256: {api_dist_hash}")
    print(f"dashboard.py  source sha256: {dash_src_hash}")
    print(f"dashboard.py  dist   sha256: {dash_dist_hash}")

    _assert(api_src_hash == api_dist_hash, "Bundled api_helper.py does not match source api_helper.py")
    _assert(dash_src_hash == dash_dist_hash, "Bundled dashboard.py does not match source dashboard.py")


def test_build_timestamp_is_newer_than_sources() -> None:
    exe_mtime = EXE_PATH.stat().st_mtime
    _assert(exe_mtime >= SOURCE_API.stat().st_mtime, "Executable is older than source api_helper.py")
    _assert(exe_mtime >= SOURCE_DASHBOARD.stat().st_mtime, "Executable is older than source dashboard.py")


def test_no_old_duplicate_source_is_preferred() -> None:
    api_matches = _duplicate_candidates("api_helper.py")
    dash_matches = _duplicate_candidates("dashboard.py")
    _assert(BUNDLED_API in api_matches, "Bundled api_helper.py not found in dist tree")
    _assert(BUNDLED_DASHBOARD in dash_matches, "Bundled dashboard.py not found in dist tree")
    _assert(api_matches.count(BUNDLED_API) == 1, "Expected a single active bundled api_helper.py path")
    _assert(dash_matches.count(BUNDLED_DASHBOARD) == 1, "Expected a single active bundled dashboard.py path")


def main() -> None:
    test_source_and_package_files_exist()
    test_bundled_api_contains_hardened_session_manager()
    test_bundled_dashboard_connection_test_uses_shared_diagnostic()
    test_bundled_mobile_reconnect_preserves_valid_auth()
    test_source_and_bundle_match()
    test_build_timestamp_is_newer_than_sources()
    test_no_old_duplicate_source_is_preferred()
    print("validate_single_broker_session_package.py: PASS")


if __name__ == "__main__":
    main()
