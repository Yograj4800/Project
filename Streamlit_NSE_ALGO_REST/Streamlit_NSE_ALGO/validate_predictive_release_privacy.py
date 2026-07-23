from __future__ import annotations

import zipfile
from pathlib import Path

import validate_predictive_package_security as pkg_validator

ROOT = Path(__file__).resolve().parent
TMP_ROOT = ROOT / "runtime" / "validator_tmp"


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _write_zip(path: Path, entries: dict[str, str]) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)


def main() -> None:
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    tmp_path = TMP_ROOT / "release_privacy"
    tmp_path.mkdir(parents=True, exist_ok=True)
    good_zip = tmp_path / "good.zip"
    bad_zip = tmp_path / "bad.zip"
    for path in (good_zip, bad_zip):
        if path.exists():
            path.unlink()

    _write_zip(
        good_zip,
        {
            "NSE_AI_Trading_Terminal/data/": "",
            "NSE_AI_Trading_Terminal/logs/": "",
            "NSE_AI_Trading_Terminal/runtime/": "",
            "NSE_AI_Trading_Terminal/data/.gitkeep": "",
            "NSE_AI_Trading_Terminal/logs/.gitkeep": "",
            "NSE_AI_Trading_Terminal/runtime/.gitkeep": "",
            "NSE_AI_Trading_Terminal/_internal/api_helper.py": "print('safe')\n",
            "NSE_AI_Trading_Terminal/_internal/streamlit/.agents/readme.md": "api_key: documented placeholder\n",
            "NSE_AI_Trading_Terminal/tests/fixtures/sanitized.db": "synthetic fixture only",
        },
    )
    violations, secrets = pkg_validator._scan_zip(good_zip)
    _assert(not violations, f"Sanitized archive should pass: {violations}")
    _assert(not secrets, f"Sanitized archive should not trigger secret scanner: {secrets}")

    _write_zip(
        bad_zip,
        {
            "NSE_AI_Trading_Terminal/data/": "",
            "NSE_AI_Trading_Terminal/logs/": "",
            "NSE_AI_Trading_Terminal/runtime/": "",
            "NSE_AI_Trading_Terminal/data/trading_data.db": "private db",
            "NSE_AI_Trading_Terminal/logs/api.log": "private log",
            "NSE_AI_Trading_Terminal/runtime/runtime_state.json": "{}",
            "NSE_AI_Trading_Terminal/_internal/dashboard.py": "API_KEY='secret-value'\n",
        },
    )
    violations, secrets = pkg_validator._scan_zip(bad_zip)
    _assert(any("trading_data.db" in item for item in violations), "Validator must flag packaged live databases")
    _assert(any("api.log" in item for item in violations), "Validator must flag runtime logs inside ZIP")
    _assert(any("dashboard.py" in item for item in secrets), "Validator must flag first-party token-like content")

    print("validate_predictive_release_privacy.py: PASS")


if __name__ == "__main__":
    main()
