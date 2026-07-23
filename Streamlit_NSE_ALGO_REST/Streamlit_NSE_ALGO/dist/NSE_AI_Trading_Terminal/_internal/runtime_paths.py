from __future__ import annotations

import os
import sys
from pathlib import Path


APP_NAME = "NSE_AI_Trading_Terminal"
PORTABLE_FLAG_NAME = "portable.flag"
RUNTIME_ROOT_ENV = "NSE_RUNTIME_ROOT"


def _is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def _source_root() -> Path:
    return Path(__file__).resolve().parent


def _exe_root() -> Path:
    return Path(sys.executable).resolve().parent


def _local_appdata_root() -> Path:
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        return Path(local_appdata).resolve() / APP_NAME
    return _source_root()


def _resolve_app_root() -> Path:
    override_root = os.environ.get(RUNTIME_ROOT_ENV, "").strip()
    if override_root:
        candidate = Path(override_root).expanduser()
        if candidate.exists():
            return candidate.resolve()

    if not _is_frozen():
        return _source_root()

    exe_root = _exe_root()
    portable_flag = exe_root / PORTABLE_FLAG_NAME
    if portable_flag.exists():
        return exe_root
    return _local_appdata_root()


SOURCE_ROOT = _source_root()
EXE_ROOT = _exe_root() if _is_frozen() else SOURCE_ROOT
APP_ROOT = _resolve_app_root()
PORTABLE_MODE = (APP_ROOT / PORTABLE_FLAG_NAME).exists() if _is_frozen() else True

DATA_DIR = APP_ROOT / "data"
LOG_DIR = APP_ROOT / "logs"
CONFIG_DIR = APP_ROOT / "config"
CACHE_DIR = APP_ROOT / "cache"
BACKUP_DIR = DATA_DIR / "backups"
RUNTIME_DIR = APP_ROOT / "runtime"
MODEL_DIR = APP_ROOT / "models"
ASSET_DIR = APP_ROOT / "assets"

DB_PATH = DATA_DIR / "trading_data.db"
API_LOG_PATH = LOG_DIR / "api.log"
ENGINE_LOG_PATH = LOG_DIR / "engine.log"
GUARDIAN_LOG_PATH = LOG_DIR / "guardian.log"
ALERT_LOG_PATH = LOG_DIR / "alerts.log"
ERROR_LOG_PATH = LOG_DIR / "error.log"
RUNTIME_STATE_PATH = RUNTIME_DIR / "runtime_state.json"
MOBILE_STATUS_PATH = RUNTIME_DIR / "mobile_status.json"
CONTROL_REQUESTS_PATH = RUNTIME_DIR / "control_requests.json"
BUILD_VALIDATION_PATH = APP_ROOT / "BUILD_VALIDATION.txt"
VERSION_PATH = APP_ROOT / "version.json"
BROKER_CREDENTIALS_PATH = CONFIG_DIR / "broker_credentials.enc"
TELEGRAM_CONFIG_PATH = CONFIG_DIR / "telegram_config.env"
MOBILE_ACCESS_CONFIG_PATH = CONFIG_DIR / "mobile_access.json"


def resource_path(name: str) -> Path:
    runtime_candidate = APP_ROOT / name
    if runtime_candidate.exists():
        return runtime_candidate
    return SOURCE_ROOT / name


TOKEN_MAP_FILE = resource_path("nse_tokens.json")
NFO_TOKEN_MAP_FILE = resource_path("nfo_tokens.json")
CONFIG_JSON_PATH = resource_path("config.json")


def ensure_runtime_dirs() -> None:
    for path in (
        DATA_DIR,
        LOG_DIR,
        CONFIG_DIR,
        CACHE_DIR,
        BACKUP_DIR,
        RUNTIME_DIR,
        MODEL_DIR,
        ASSET_DIR,
    ):
        path.mkdir(parents=True, exist_ok=True)


def ensure_portable_flag() -> None:
    if _is_frozen():
        flag_path = EXE_ROOT / PORTABLE_FLAG_NAME
        if not flag_path.exists():
            flag_path.touch()


def describe_runtime() -> dict[str, str]:
    return {
        "app_root": str(APP_ROOT),
        "exe_root": str(EXE_ROOT),
        "source_root": str(SOURCE_ROOT),
        "portable_mode": str(PORTABLE_MODE),
        "db_path": str(DB_PATH),
        "log_dir": str(LOG_DIR),
        "config_dir": str(CONFIG_DIR),
        "cache_dir": str(CACHE_DIR),
        "runtime_dir": str(RUNTIME_DIR),
    }
