from __future__ import annotations

import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent

BLOCKED_NAMES = {".env", "mobile_access.json", "launcher_debug.log"}
BLOCKED_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".log"}
ABSOLUTE_PATH_PATTERNS = (
    re.compile(r"[A-Za-z]:\\Users\\"),
    re.compile(r"/Users/"),
)
PLACEHOLDER_TOKENS = ("YOUR_", "PLACEHOLDER", "EXAMPLE", "DUMMY", "SAMPLE", "<", ">")
SECRET_ASSIGNMENT_PATTERNS = (
    ("api_key_like", re.compile(r'"api_key"\s*:\s*"([^"]+)"', re.IGNORECASE)),
    ("client_id_like", re.compile(r'"client_id"\s*:\s*"([^"]+)"', re.IGNORECASE)),
    ("token_like", re.compile(r"\b(jwt|refresh_token|feed_token|bot_token)\b\s*[:=]\s*['\"]([^'\"]+)['\"]", re.IGNORECASE)),
)


def main() -> int:
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "Algo_V2_Fixed_V96d_Legacy_Reliability_Final.zip"
    proc = subprocess.run([sys.executable, str(HERE / "build_clean_release_zip.py")], capture_output=True, text=True)
    if proc.returncode != 0 or not target.exists():
        print("FAIL validate_release_security")
        print(json.dumps([{"file": str(target), "category": "missing_release_zip", "location": "zip"}], indent=2))
        return 1
    findings = []
    with zipfile.ZipFile(target, "r") as zf:
        for name in zf.namelist():
            path = Path(name)
            lower_name = path.name.lower()
            if path.name in BLOCKED_NAMES:
                findings.append({"file": name, "category": "blocked_name", "location": path.name})
            if path.suffix.lower() in BLOCKED_SUFFIXES:
                findings.append({"file": name, "category": "runtime_artifact", "location": path.suffix.lower()})
            if lower_name == ".env":
                findings.append({"file": name, "category": "credentials", "location": ".env"})
            if path.suffix.lower() in {".py", ".json", ".txt", ".md", ".bat", ".spec", ".example"}:
                if path.name == "validate_release_security.py":
                    continue
                try:
                    text = zf.read(name).decode("utf-8", errors="ignore")
                except Exception:
                    text = ""
                for pattern in ABSOLUTE_PATH_PATTERNS:
                    if pattern.search(text):
                        findings.append({"file": name, "category": "user_path", "location": pattern.pattern})
                        break
                for category, pattern in SECRET_ASSIGNMENT_PATTERNS:
                    if lower_name == ".env.example":
                        continue
                    match = pattern.search(text)
                    if not match:
                        continue
                    value = next((grp for grp in match.groups()[::-1] if grp), "")
                    if any(token in value.upper() for token in PLACEHOLDER_TOKENS):
                        continue
                    findings.append({"file": name, "category": category, "location": path.name})
                    break
    if findings:
        print("FAIL validate_release_security")
        print(json.dumps(findings, indent=2))
        return 1
    print("PASS validate_release_security")
    print(json.dumps({"zip": str(target), "findings": []}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
