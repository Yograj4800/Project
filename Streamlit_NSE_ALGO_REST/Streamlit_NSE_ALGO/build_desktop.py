from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path


RELEASE_ZIP_NAME = "Streamlit_NSE_ALGO_PREDICTIVE_V2_ANALYTICS_FIXED.zip"
RELEASE_RUNTIME_DIRS = ("data", "logs", "runtime")
RELEASE_EMPTY_DIRS = ("data", "logs", "cache", "runtime")
RELEASE_EXCLUDE_PATTERNS = (
    ".env",
    "*.db",
    "*.sqlite",
    "*.sqlite3",
    "*.log",
    "*.tmp",
    "*.bak",
)
RELEASE_EXCLUDE_PARTS = {
    "__pycache__",
    ".pytest_cache",
}
RELEASE_EXCLUDE_PATHS = {
    ("data", "backups"),
}
RELEASE_SECRET_FILENAMES = {
    ".env",
    "credentials.json",
    "secrets.toml",
    "broker_credentials.json",
}


def _long_path(path: Path) -> str:
    raw = str(path.resolve())
    return raw if raw.startswith("\\\\?\\") else f"\\\\?\\{raw}"


def _release_relative_parts(path: Path, root: Path) -> tuple[str, ...]:
    rel = path.relative_to(root)
    return tuple(part.lower() for part in rel.parts)


def _should_exclude_release_path(path: Path, root: Path) -> bool:
    parts = _release_relative_parts(path, root)
    if any(part in RELEASE_EXCLUDE_PARTS for part in parts):
        return True
    if len(parts) >= 2 and tuple(parts[:2]) in RELEASE_EXCLUDE_PATHS:
        return True
    if path.is_file():
        if path.name.lower() in {name.lower() for name in RELEASE_SECRET_FILENAMES}:
            return True
        return any(path.match(pattern) for pattern in RELEASE_EXCLUDE_PATTERNS)
    return False


def _ensure_release_placeholder(dir_path: Path) -> None:
    dir_path.mkdir(parents=True, exist_ok=True)
    placeholder = dir_path / ".gitkeep"
    if not placeholder.exists():
        placeholder.write_text("", encoding="utf-8")


def _prune_release_artifact(release_dir: Path) -> None:
    for path in sorted(release_dir.rglob("*"), reverse=True):
        if not path.exists():
            continue
        if _should_exclude_release_path(path, release_dir):
            if path.is_dir():
                shutil.rmtree(_long_path(path), ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
    for folder_name in RELEASE_RUNTIME_DIRS:
        _ensure_release_placeholder(release_dir / folder_name)


def _create_release_zip(release_dir: Path, zip_path: Path) -> None:
    if zip_path.exists():
        zip_path.unlink()
    zip_root = release_dir.name
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for folder_name in RELEASE_RUNTIME_DIRS:
            folder = release_dir / folder_name
            zf.writestr(f"{zip_root}/{folder_name}/", "")
            placeholder = folder / ".gitkeep"
            if placeholder.exists():
                zf.write(placeholder, f"{zip_root}/{folder_name}/.gitkeep")
        for path in sorted(release_dir.rglob("*")):
            if path.is_dir():
                continue
            if _should_exclude_release_path(path, release_dir):
                continue
            rel = path.relative_to(release_dir).as_posix()
            if rel in {f"{name}/.gitkeep" for name in RELEASE_RUNTIME_DIRS}:
                continue
            zf.write(path, f"{zip_root}/{rel}")


def stage_release_root(root: Path, release_dir: Path) -> None:
    for folder_name in ("config", "models", "assets"):
        source_dir = root / folder_name
        target_dir = release_dir / folder_name
        if source_dir.exists():
            shutil.copytree(_long_path(source_dir), _long_path(target_dir), dirs_exist_ok=True)
        else:
            target_dir.mkdir(parents=True, exist_ok=True)

    for folder_name in RELEASE_EMPTY_DIRS:
        _ensure_release_placeholder(release_dir / folder_name)

    for file_name in ("portable.flag", "version.json"):
        source_file = root / file_name
        if source_file.exists():
            shutil.copy2(_long_path(source_file), _long_path(release_dir / file_name))

    for secret_name in RELEASE_SECRET_FILENAMES:
        for path in release_dir.rglob(secret_name):
            try:
                path.unlink()
            except Exception:
                pass
    _prune_release_artifact(release_dir)


def run(mode: str) -> int:
    root = Path(__file__).resolve().parent
    temp_root = root / "_b"
    dist_dir = root / "dist"
    legacy_build_dir = root / "build"
    temp_dist_dir = temp_root / "d"
    work_dir = temp_root / "w"
    spec_dir = temp_root / "s"
    release_dir = dist_dir / "NSE_AI_Trading_Terminal"
    temp_release_dir = temp_dist_dir / "NSE_AI_Trading_Terminal"
    release_zip = dist_dir / RELEASE_ZIP_NAME
    scratch_dir = temp_root / "t"

    # Start from a genuinely clean Desktop build state so stale bundled Python
    # files cannot survive via an old dist/work/spec tree.
    for stale_path in (legacy_build_dir, release_dir, temp_root, release_zip):
        if stale_path.exists():
            if stale_path.is_dir():
                shutil.rmtree(_long_path(stale_path), ignore_errors=True)
            else:
                stale_path.unlink(missing_ok=True)
    spec_dir.mkdir(parents=True, exist_ok=True)
    scratch_dir.mkdir(parents=True, exist_ok=True)

    select_pyd = subprocess.check_output(
        [sys.executable, "-c", "import select; print(select.__file__)"],
        text=True,
    ).strip()
    streamlit_static = subprocess.check_output(
        [sys.executable, "-c", "import streamlit.file_util; print(streamlit.file_util.get_static_dir())"],
        text=True,
    ).strip()

    args = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--distpath",
        str(temp_dist_dir),
        "--workpath",
        str(work_dir),
        "--specpath",
        str(spec_dir),
        "--name",
        "NSE_AI_Trading_Terminal",
        "--contents-directory",
        "_internal",
        "--hidden-import",
        "select",
        "--hidden-import",
        "SmartApi",
        "--hidden-import",
        "pyotp",
        "--copy-metadata",
        "streamlit",
        "--collect-all",
        "streamlit",
        "--collect-all",
        "SmartApi",
        "--collect-all",
        "pyotp",
        "--add-binary",
        f"{select_pyd};.",
        "--add-data",
        f"{streamlit_static};streamlit/static",
    ]

    for name in (
        "dashboard.py",
        "api_helper.py",
        "authority_engine.py",
        "backtesting_metrics.py",
        "desktop_logging.py",
        "desktop_runtime.py",
        "desktop_security.py",
        "fo_strategies.py",
        "launcher.py",
        "market_cache.py",
        "market_intelligence.py",
        "mobile_control_adapter.py",
        "mobile_dashboard.py",
        "mobile_state_adapter.py",
        "notifications.py",
        "runtime_paths.py",
        "strategies.py",
        "trade_guardian.py",
        "config.json",
        "version.json",
        "portable.flag",
        "nfo_tokens.json",
        "nse_tokens.json",
    ):
        args.extend(["--add-data", f"{root / name};."])

    if mode == "release":
        args.append("--windowed")
        icon_path = root / "assets" / "app.ico"
        if icon_path.exists():
            args.extend(["--icon", str(icon_path)])

    args.append("launcher.py")

    build_env = os.environ.copy()
    build_env["TMP"] = str(scratch_dir)
    build_env["TEMP"] = str(scratch_dir)
    build_env["TMPDIR"] = str(scratch_dir)
    build_env["PYINSTALLER_CONFIG_DIR"] = str(temp_root / "p")

    result = subprocess.run(args, cwd=root, env=build_env)
    if result.returncode != 0 and not temp_release_dir.exists():
        return result.returncode

    shutil.copytree(_long_path(temp_release_dir), _long_path(release_dir))
    stage_release_root(root, release_dir)

    validate = subprocess.run(
        [sys.executable, "validate_desktop_build.py", str(release_dir)],
        cwd=root,
        text=True,
        capture_output=True,
    )
    (release_dir / "BUILD_VALIDATION.txt").write_text(validate.stdout, encoding="utf-8")
    if validate.returncode != 0:
        return validate.returncode

    if mode == "release":
        _create_release_zip(release_dir, release_zip)
        zip_validate = subprocess.run(
            [sys.executable, "validate_predictive_package_security.py", "--zip", str(release_zip)],
            cwd=root,
            text=True,
            capture_output=True,
        )
        (release_dir / "PACKAGE_SECURITY_VALIDATION.txt").write_text(zip_validate.stdout + zip_validate.stderr, encoding="utf-8")
        if zip_validate.returncode != 0:
            return zip_validate.returncode
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("debug", "release"), required=True)
    args = parser.parse_args()
    return run(args.mode)


if __name__ == "__main__":
    raise SystemExit(main())
