from __future__ import annotations

import hashlib
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DIST_ROOT = ROOT / "dist" / "NSE_AI_Trading_Terminal"
INTERNAL_ROOT = DIST_ROOT / "_internal"


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalized_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")


def main() -> None:
    _assert(DIST_ROOT.exists(), "dist/NSE_AI_Trading_Terminal is missing")
    _assert(INTERNAL_ROOT.exists(), "dist/_internal is missing")

    pairs = [
        ("api_helper.py", ROOT / "api_helper.py", INTERNAL_ROOT / "api_helper.py"),
        ("dashboard.py", ROOT / "dashboard.py", INTERNAL_ROOT / "dashboard.py"),
        ("market_intelligence.py", ROOT / "market_intelligence.py", INTERNAL_ROOT / "market_intelligence.py"),
    ]
    for label, src, dist in pairs:
        _assert(src.exists(), f"Source {label} is missing")
        _assert(dist.exists(), f"Bundled {label} is missing")
        src_hash = _sha256(src)
        dist_hash = _sha256(dist)
        print(f"{label} source sha256: {src_hash}")
        print(f"{label} dist   sha256: {dist_hash}")
        _assert(src_hash == dist_hash, f"Bundled {label} does not match source {label}")

    bundled_dashboard = _normalized_text(INTERNAL_ROOT / "dashboard.py")
    bundled_market = _normalized_text(INTERNAL_ROOT / "market_intelligence.py")
    _assert('"_alert_admission_mode", "PREDICTIVE_V2_SHADOW"' in bundled_dashboard, "Bundled dashboard default mode must remain Shadow")
    _assert("PREDICTIVE_V2_SHADOW" in bundled_market, "Bundled market_intelligence.py is missing Shadow mode support")
    _assert("CURRENT_STRICT" in bundled_market, "Bundled market_intelligence.py must retain current strict mode")
    _assert("evaluate_alert_admission_pipeline" in bundled_market, "Bundled market_intelligence.py is missing the predictive admission pipeline")
    _assert("alert_candidate_audit" in _normalized_text(INTERNAL_ROOT / "api_helper.py"), "Bundled api_helper.py is missing candidate audit support")

    for forbidden in (DIST_ROOT / ".env", DIST_ROOT / ".env.example", INTERNAL_ROOT / ".env"):
        _assert(not forbidden.exists(), f"Secret-bearing file should not be packaged: {forbidden}")

    print("validate_predictive_admission_package.py: PASS")


if __name__ == "__main__":
    main()
