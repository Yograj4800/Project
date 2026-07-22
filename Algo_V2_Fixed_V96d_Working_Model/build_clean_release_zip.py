from __future__ import annotations

import json
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
TARGET = HERE / "Algo_V2_Fixed_V96d_Legacy_Reliability_Final.zip"

EXCLUDED_DIRS = {
    "__pycache__",
    ".pytest_cache",
    "build",
    "logs",
}
EXCLUDED_SUFFIXES = {
    ".db",
    ".sqlite",
    ".sqlite3",
    ".log",
    ".tmp",
}
EXCLUDED_NAMES = {
    ".env",
    "mobile_access.json",
    "launcher_debug.log",
    "build_exit_code.txt",
    "build_probe_output.txt",
    "build_stderr.log",
    "build_stderr_clean.log",
    "build_stdout.log",
    "build_stdout_clean.log",
    "build_verify_output.log",
    "final_accept_build.log",
    "final_smoke_build.log",
}
KEEP_EMPTY_DIRS = {"data", "runtime", "logs"}


def should_exclude(path: Path) -> bool:
    rel = path.relative_to(HERE)
    if any(part in EXCLUDED_DIRS for part in rel.parts):
        return True
    if path.name in EXCLUDED_NAMES:
        return True
    if path.suffix.lower() in EXCLUDED_SUFFIXES:
        return True
    return False


def build_release_zip() -> dict:
    packaged: list[str] = []
    excluded: list[str] = []
    if TARGET.exists():
        TARGET.unlink()
    with zipfile.ZipFile(TARGET, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for keep_dir in KEEP_EMPTY_DIRS:
            zf.writestr(f"{keep_dir}/.gitkeep", "")
            packaged.append(f"{keep_dir}/.gitkeep")
        for path in sorted(HERE.rglob("*")):
            if path == TARGET or path.is_dir():
                continue
            rel = path.relative_to(HERE)
            if should_exclude(path):
                excluded.append(str(rel).replace("\\", "/"))
                continue
            zf.write(path, arcname=str(rel).replace("\\", "/"))
            packaged.append(str(rel).replace("\\", "/"))
    report = {
        "zip": str(TARGET),
        "packaged_count": len(packaged),
        "excluded_count": len(excluded),
        "excluded": excluded,
    }
    print(json.dumps(report, indent=2))
    return report


if __name__ == "__main__":
    build_release_zip()
