from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parent
DIST_INTERNAL = ROOT / "dist" / "NSE_AI_Trading_Terminal" / "_internal"


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _require_contains(path: Path, needle: str) -> None:
    text = path.read_text(encoding="utf-8", errors="ignore")
    _assert(needle in text, f"{path.name} is missing required text: {needle}")


def _require_absent(path: Path, needle: str) -> None:
    text = path.read_text(encoding="utf-8", errors="ignore")
    _assert(needle not in text, f"{path.name} still contains retired text: {needle}")


def _extract_block(text: str, start_marker: str, end_marker: str) -> str:
    start = text.find(start_marker)
    _assert(start >= 0, f"Missing marker: {start_marker}")
    end = text.find(end_marker, start)
    _assert(end >= 0, f"Missing marker: {end_marker}")
    return text[start:end]


def main() -> None:
    _assert(DIST_INTERNAL.exists(), "dist/_internal does not exist. Build the desktop package before running package validation.")
    bundled_api = DIST_INTERNAL / "api_helper.py"
    bundled_dashboard = DIST_INTERNAL / "dashboard.py"
    _assert(bundled_api.exists(), "Bundled api_helper.py is missing")
    _assert(bundled_dashboard.exists(), "Bundled dashboard.py is missing")

    bundled_api_text = bundled_api.read_text(encoding="utf-8", errors="ignore")
    _require_contains(bundled_api, "\"rest_state\"")
    _require_contains(bundled_api, "request_history_warmup(")
    _require_contains(bundled_api, "_HISTORY_REQUEST_LOCK")
    circuit_block = _extract_block(bundled_api_text, "class _CircuitBreaker:", "_CIRCUIT = _CircuitBreaker()")
    _assert("_CONNECTION_STATUS[\"state\"]   = \"failed\"" not in circuit_block, "Bundled circuit breaker still writes generic connection failure state")
    _assert("_update_rest_status(" in circuit_block, "Bundled circuit breaker is missing REST-specific state updates")
    _require_contains(bundled_dashboard, "\"rest_state\": rest_state")
    _require_contains(bundled_dashboard, "\"history_state\": history_state")

    print("validate_rest_rate_limit_package.py: OK")


if __name__ == "__main__":
    main()
