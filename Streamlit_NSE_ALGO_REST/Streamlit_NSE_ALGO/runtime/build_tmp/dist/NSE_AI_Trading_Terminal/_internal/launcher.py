from __future__ import annotations

import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

import webview
from streamlit import config as st_config
from streamlit import file_util as st_file_util
from streamlit.web import bootstrap as st_bootstrap

from desktop_logging import configure_logging, get_logger, shutdown_logging
from desktop_runtime import (
    acquire_single_instance,
    active_live_positions_present,
    backup_database,
    collect_build_identity,
    find_available_port,
    graceful_runtime_shutdown,
    load_version_metadata,
    load_runtime_state,
    mark_shutdown,
    mark_startup,
    release_single_instance,
    run_preflight,
    show_message_box,
    write_preflight_log,
)
from runtime_paths import APP_ROOT, SOURCE_ROOT, ensure_portable_flag, ensure_runtime_dirs


APP_TITLE = "NSE AI Trading Terminal"
HOST = "127.0.0.1"
STARTUP_TIMEOUT_SEC = 90
STREAMLIT_ERROR = None
SELECTED_PORT = 8501
LOGGER = get_logger("desktop")
_SHUTDOWN_LOCK = threading.Lock()
_SHUTDOWN_COMPLETE = False


def _long_path(path: Path) -> str:
    raw = str(path.resolve())
    return raw if raw.startswith("\\\\?\\") else f"\\\\?\\{raw}"


def _path_exists(path: Path) -> bool:
    try:
        return os.path.exists(_long_path(path))
    except OSError:
        return path.exists()


def prepare_streamlit_static_dir(dashboard_path: Path) -> Path | None:
    bundled_static_dir = dashboard_path.parent / "streamlit" / "static"
    manifest_path = bundled_static_dir / "manifest.json"
    if not _path_exists(manifest_path):
        return None

    # Keep runtime data beside the EXE, but serve Streamlit's read-only frontend
    # bundle from a short temp path to avoid Windows MAX_PATH asset failures.
    static_stamp = str(os.path.getmtime(_long_path(manifest_path)))
    short_static_dir = Path(tempfile.gettempdir()) / "nse_ai_terminal_static" / static_stamp
    short_manifest = short_static_dir / "manifest.json"

    if not short_manifest.exists():
        if short_static_dir.exists():
            shutil.rmtree(_long_path(short_static_dir), ignore_errors=True)
        short_static_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(_long_path(bundled_static_dir), _long_path(short_static_dir), dirs_exist_ok=True)

    return short_static_dir


def get_base_path() -> Path:
    if getattr(sys, "frozen", False):
        bundled_root = APP_ROOT / "_internal"
        if bundled_root.exists():
            return bundled_root
        return APP_ROOT
    return SOURCE_ROOT


def start_streamlit(dashboard_path: Path) -> None:
    global STREAMLIT_ERROR
    try:
        st_bootstrap._set_up_signal_handler = lambda _server: None
        original_get_option = st_config.get_option

        def patched_get_option(key: str):
            if key == "global.developmentMode":
                return False
            if key == "global.maxCachedMessageAge":
                # This app mixes frequent fragment refreshes with regular
                # full-script reruns. Streamlit's default of 2 completed runs
                # is too small for the desktop client to reliably resolve
                # cached ForwardMsg hashes, which can surface as
                # "Cached ForwardMsg MISS" connection popups.
                return 120
            if key == "server.headless":
                return True
            if key == "server.address":
                return HOST
            if key == "server.port":
                return SELECTED_PORT
            if key == "browser.serverAddress":
                return HOST
            if key == "browser.serverPort":
                return SELECTED_PORT
            if key == "browser.gatherUsageStats":
                return False
            return original_get_option(key)

        st_config.get_option = patched_get_option
        bundled_static_dir = prepare_streamlit_static_dir(dashboard_path)
        if bundled_static_dir is not None and bundled_static_dir.exists():
            LOGGER.info("Serving Streamlit static assets from %s", bundled_static_dir)
            st_file_util.get_static_dir = lambda: str(bundled_static_dir)
        st_bootstrap.run(str(dashboard_path), False, [], {})
    except Exception as ex:
        STREAMLIT_ERROR = ex
        LOGGER.exception("Streamlit bootstrap failed")


def wait_for_port(host: str, port: int, timeout_sec: int, worker: threading.Thread | None = None) -> bool:
    start = time.time()
    while time.time() - start < timeout_sec:
        if worker is not None and not worker.is_alive():
            return False
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return True
        except OSError:
            time.sleep(0.5)
    return False


def launch_streamlit(base_dir: Path) -> threading.Thread:
    dashboard_path = base_dir / "dashboard.py"
    if not dashboard_path.exists():
        raise FileNotFoundError(f"dashboard.py not found at: {dashboard_path}")
    os.chdir(str(base_dir))
    thread = threading.Thread(target=start_streamlit, args=(dashboard_path,), daemon=True, name="StreamlitServer")
    thread.start()
    return thread


def _handle_window_closing() -> bool | None:
    if active_live_positions_present():
        result = show_message_box(
            APP_TITLE,
            "An active live position is detected.\n\nClosing the terminal may stop Guardian monitoring.\n\nPress Yes to close the terminal or No to cancel.",
            0x00000004 | 0x00000030,
        )
        if result != 6:
            return False
    return None


def _shutdown(streamlit_thread: threading.Thread) -> None:
    global _SHUTDOWN_COMPLETE
    with _SHUTDOWN_LOCK:
        if _SHUTDOWN_COMPLETE:
            return
        _SHUTDOWN_COMPLETE = True
    try:
        graceful_runtime_shutdown()
        mark_shutdown(clean=True, extra={"last_port": SELECTED_PORT})
    except Exception:
        LOGGER.exception("Controlled shutdown failed")
        mark_shutdown(clean=False, extra={"last_port": SELECTED_PORT})
    finally:
        release_single_instance()
        shutdown_logging()
        if streamlit_thread.is_alive():
            time.sleep(1.0)


def _on_window_closed(streamlit_thread: threading.Thread):
    _shutdown(streamlit_thread)


def main() -> None:
    global SELECTED_PORT

    configure_logging()
    ensure_portable_flag()
    ensure_runtime_dirs()
    version_meta = load_version_metadata()

    if not acquire_single_instance():
        show_message_box(APP_TITLE, "NSE AI Trading Terminal is already running.", 0x00000010)
        return

    try:
        SELECTED_PORT = find_available_port()
    except Exception as exc:
        show_message_box(APP_TITLE, f"Startup failed.\n\n{exc}", 0x00000010)
        release_single_instance()
        return

    prior_state = load_runtime_state()
    if prior_state.get("last_clean_shutdown") is False:
        try:
            backup_database("unclean_shutdown_recovery")
        except Exception:
            LOGGER.exception("Database backup before recovery failed")

    mark_startup(version_meta)
    preflight_results = run_preflight()
    write_preflight_log(preflight_results)
    failed_required = [result for result in preflight_results if result.required and not result.passed]
    if failed_required:
        details = "\n".join(f"- {item.name}: {item.detail}" for item in failed_required[:8])
        show_message_box(APP_TITLE, f"STARTUP FAILED\n\n{details}", 0x00000010)
        mark_shutdown(clean=False, extra={"preflight_failed": True})
        release_single_instance()
        return

    base_dir = get_base_path()
    build_info = collect_build_identity(base_dir)
    LOGGER.info(
        "[BuildInfo] build_timestamp=%s git_commit=%s dashboard_sha=%s trade_guardian_sha=%s market_intelligence_sha=%s authority_engine_sha=%s app_mode=DESKTOP dashboard_path=%s api_helper_path=%s build_version=%s strategy_sync_version=%s cwd=%s",
        build_info.get("build_timestamp", "unknown"),
        build_info.get("git_commit", "unknown"),
        build_info.get("dashboard_sha", "unknown"),
        build_info.get("trade_guardian_sha", "unknown"),
        build_info.get("market_intelligence_sha", "unknown"),
        build_info.get("authority_engine_sha", "unknown"),
        base_dir / "dashboard.py",
        base_dir / "api_helper.py",
        version_meta.get("Desktop Build Version", "unknown"),
        "strategy_sync_async_session_aware_20260708",
        os.getcwd(),
    )
    streamlit_thread = launch_streamlit(base_dir)

    if not wait_for_port(HOST, SELECTED_PORT, STARTUP_TIMEOUT_SEC, streamlit_thread):
        hint = f" Streamlit thread error: {STREAMLIT_ERROR!r}" if STREAMLIT_ERROR is not None else ""
        raise RuntimeError("Streamlit server failed to start within timeout." + hint)

    window = webview.create_window(
        APP_TITLE,
        f"http://{HOST}:{SELECTED_PORT}/?desktop_build={version_meta.get('desktop_build_version', 'unknown')}&ts={int(time.time())}",
        width=1600,
        height=950,
        min_size=(1100, 700),
        resizable=True,
        confirm_close=True,
    )
    window.events.closing += _handle_window_closing
    if hasattr(window.events, "closed"):
        window.events.closed += lambda: _on_window_closed(streamlit_thread)
    webview.start()
    _shutdown(streamlit_thread)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        LOGGER.exception("Launcher failed")
        mark_shutdown(clean=False, extra={"launcher_error": traceback.format_exc()[-1200:]})
        release_single_instance()
        shutdown_logging()
        raise
