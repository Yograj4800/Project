from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

VALIDATORS = [
    "validate_legacy_behavior_preserved.py",
    "validate_single_broker_login.py",
    "validate_broker_session_preservation.py",
    "validate_websocket_tick_continuity.py",
    "validate_live_history_minimal_mode.py",
    "validate_live_candle_builder.py",
    "validate_history_scheduler_limits.py",
    "validate_backend_ui_decoupling.py",
    "validate_guardian_authority_preserved.py",
    "validate_runtime_watchdogs.py",
    "validate_full_session_responsiveness.py",
    "validate_release_parity.py",
    "validate_release_security.py",
]


def main() -> int:
    failures = []
    env = dict(**os.environ, PYTHONIOENCODING="utf-8")
    subprocess.run([sys.executable, str(HERE / "build_clean_release_zip.py")], capture_output=True, text=True, env=env)
    for name in VALIDATORS:
        proc = subprocess.run([sys.executable, str(HERE / name)], capture_output=True, text=True, env=env)
        print(f"=== {name} ===")
        print(proc.stdout)
        if proc.returncode != 0:
            print(proc.stderr)
            failures.append(name)
    if failures:
        print("FAIL run_legacy_reliability_validators")
        for name in failures:
            print(name)
        return 1
    print("PASS run_legacy_reliability_validators")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
