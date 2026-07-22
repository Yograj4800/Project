from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent

CRITICAL = [
    "api_helper.py",
    "dashboard.py",
    "trade_guardian.py",
    "market_intelligence.py",
    "backend_runtime.py",
]
RELEASE_ZIP = HERE / "Algo_V2_Fixed_V96d_Legacy_Reliability_Final.zip"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def main() -> int:
    build_exe = HERE / "dist" / "NSE_AI_Trading_Terminal" / "NSE_AI_Trading_Terminal.exe"
    manifest = HERE / "release_manifest.json"
    if not RELEASE_ZIP.exists():
        subprocess.run([sys.executable, str(HERE / "build_clean_release_zip.py")], capture_output=True, text=True)
    files = {}
    for name in CRITICAL:
        path = HERE / name
        if not path.exists():
            raise SystemExit(f"FAIL validate_release_parity missing {name}")
        files[name] = sha256(path)
    zip_entries = []
    if RELEASE_ZIP.exists():
        with zipfile.ZipFile(RELEASE_ZIP, "r") as zf:
            zip_entries = zf.namelist()
    payload = {
        "generated_at": datetime.now().isoformat(),
        "build_exists": build_exe.exists(),
        "release_zip_exists": RELEASE_ZIP.exists(),
        "critical_hashes": files,
        "critical_modules_in_zip": {name: name in zip_entries for name in CRITICAL},
    }
    missing_from_zip = [name for name in CRITICAL if RELEASE_ZIP.exists() and name not in zip_entries]
    if RELEASE_ZIP.exists() and missing_from_zip:
        raise SystemExit(f"FAIL validate_release_parity missing zipped modules: {', '.join(missing_from_zip)}")
    manifest.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print("PASS validate_release_parity")
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
