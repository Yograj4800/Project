from __future__ import annotations

import sys
from pathlib import Path

from desktop_runtime import run_build_validation


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: python validate_desktop_build.py <release_root>")
        return 1
    release_root = Path(sys.argv[1]).resolve()
    checks = run_build_validation(release_root)
    for status, name, detail in checks:
        print(f"{status} | {name} | {detail}")
    return 0 if all(status != "FAIL" for status, _, _ in checks) else 2


if __name__ == "__main__":
    raise SystemExit(main())
