from __future__ import annotations

import argparse
import re
import zipfile
from pathlib import Path, PurePosixPath


ROOT = Path(__file__).resolve().parent
DEFAULT_ZIP = ROOT / "dist" / "Streamlit_NSE_ALGO_PREDICTIVE_V2_ANALYTICS_FIXED.zip"
APP_DIR_NAME = "NSE_AI_Trading_Terminal"
ALLOWED_FIXTURE_PARTS = ("tests", "fixtures")
FORBIDDEN_FILENAMES = {
    ".env",
    "credentials.json",
    "secrets.toml",
    "broker_credentials.json",
}
FORBIDDEN_EXTENSIONS = {".db", ".sqlite", ".sqlite3", ".log", ".tmp", ".bak"}
FORBIDDEN_RUNTIME_PREFIXES = {
    ("logs",),
    ("runtime",),
    ("data", "backups"),
}
SECRET_PATTERNS = {
    "api_key": re.compile(r"\bapi[_-]?key\b\s*[:=]\s*[\"'][^\"']+[\"']", re.IGNORECASE),
    "jwt_token": re.compile(r"\bjwt[_-]?token\b\s*[:=]\s*[\"'][^\"']+[\"']", re.IGNORECASE),
    "refresh_token": re.compile(r"\brefresh[_-]?token\b\s*[:=]\s*[\"'][^\"']+[\"']", re.IGNORECASE),
    "feed_token": re.compile(r"\bfeed[_-]?token\b\s*[:=]\s*[\"'][^\"']+[\"']", re.IGNORECASE),
    "telegram_token": re.compile(r"\btelegram[_-]?token\b\s*[:=]\s*[\"'][^\"']+[\"']", re.IGNORECASE),
    "totp_secret": re.compile(r"\btotp(?:[_-]?secret)?\b\s*[:=]\s*[\"'][^\"']+[\"']", re.IGNORECASE),
}
FIRST_PARTY_TEXT_SUFFIXES = {".py", ".json", ".txt", ".md", ".toml", ".env", ".ini"}


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def _entry_parts(info: zipfile.ZipInfo) -> tuple[str, ...]:
    path = PurePosixPath(info.filename)
    parts = tuple(part.lower() for part in path.parts if part not in ("", "."))
    if parts and parts[0].lower() == APP_DIR_NAME.lower():
        return parts[1:]
    return parts


def _is_dir(info: zipfile.ZipInfo) -> bool:
    return info.is_dir() or info.filename.endswith("/")


def _is_allowed_fixture(parts: tuple[str, ...]) -> bool:
    return len(parts) >= 2 and tuple(parts[:2]) == ALLOWED_FIXTURE_PARTS


def _should_skip_third_party_text(parts: tuple[str, ...]) -> bool:
    return ("streamlit" in parts and ".agents" in parts) or ("site-packages" in parts)


def _is_first_party_text(parts: tuple[str, ...], suffix: str) -> bool:
    if suffix not in FIRST_PARTY_TEXT_SUFFIXES:
        return False
    if _should_skip_third_party_text(parts):
        return False
    return not parts or parts[0] not in {"_internal"} or parts[-1] in {
        "api_helper.py",
        "dashboard.py",
        "market_intelligence.py",
        "build_desktop.py",
        "analyze_predictive_admission.py",
        "reconcile_predictive_outcomes.py",
        "runtime_paths.py",
    }


def _scan_zip(zip_path: Path) -> tuple[list[str], list[str]]:
    violations: list[str] = []
    secret_hits: list[str] = []
    with zipfile.ZipFile(zip_path) as zf:
        infos = zf.infolist()
        names = {PurePosixPath(info.filename).as_posix().rstrip("/") for info in infos}
        for required in ("data", "logs", "runtime"):
            _assert(
                f"{APP_DIR_NAME}/{required}" in names or required in names,
                f"ZIP is missing required runtime directory: {required}",
            )

        for info in infos:
            if _is_dir(info):
                continue
            parts = _entry_parts(info)
            suffix = PurePosixPath(info.filename).suffix.lower()
            filename = PurePosixPath(info.filename).name.lower()
            if filename in FORBIDDEN_FILENAMES and not _is_allowed_fixture(parts):
                violations.append(f"{info.filename}: forbidden secret file")
            if suffix in FORBIDDEN_EXTENSIONS and not _is_allowed_fixture(parts):
                violations.append(f"{info.filename}: forbidden packaged file type")
            if any(parts[: len(prefix)] == prefix for prefix in FORBIDDEN_RUNTIME_PREFIXES):
                if not (len(parts) == 2 and parts[-1] == ".gitkeep"):
                    violations.append(f"{info.filename}: forbidden runtime/backups payload")
            if filename.endswith(".db") and "backup" in filename and not _is_allowed_fixture(parts):
                violations.append(f"{info.filename}: forbidden backup database")

            if not _is_first_party_text(parts, suffix):
                continue
            try:
                text = zf.read(info).decode("utf-8", errors="ignore")
            except Exception:
                continue
            for line_no, line in enumerate(text.splitlines(), start=1):
                for category, pattern in SECRET_PATTERNS.items():
                    if pattern.search(line):
                        secret_hits.append(f"{info.filename}: {category} line {line_no}")
    return violations, secret_hits


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--zip", default=str(DEFAULT_ZIP), help="Path to the release ZIP")
    args = parser.parse_args()

    zip_path = Path(args.zip)
    _assert(zip_path.exists(), f"Release ZIP is missing: {zip_path}")
    violations, secret_hits = _scan_zip(zip_path)
    _assert(not violations, "Package privacy violations found:\n" + "\n".join(violations))
    _assert(not secret_hits, "Secret-like content found in first-party packaged text:\n" + "\n".join(secret_hits))
    print("validate_predictive_package_security.py: PASS")


if __name__ == "__main__":
    main()
