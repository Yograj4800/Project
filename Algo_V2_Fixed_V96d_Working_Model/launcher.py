import os
import socket
import sys
import threading
import time
import traceback
from pathlib import Path

import webview
from streamlit import file_util as st_file_util
from streamlit import config as st_config
from streamlit.web import bootstrap as st_bootstrap

APP_TITLE = "NSE AI Trading Terminal"
HOST = "127.0.0.1"
PORT = 8501
STARTUP_TIMEOUT_SEC = 90
STREAMLIT_ERROR = None


def get_base_path() -> Path:
    if getattr(sys, "frozen", False):
        # One-dir: prefer the EXE folder.
        exe_dir = Path(sys.executable).resolve().parent
        if (exe_dir / "dashboard.py").exists():
            return exe_dir

        # Dev convenience: if launched from source tree, allow cwd dashboard.
        cwd = Path.cwd()
        if (cwd / "dashboard.py").exists():
            return cwd

        # One-file fallback: extracted runtime folder.
        if hasattr(sys, "_MEIPASS"):
            meipass = Path(getattr(sys, "_MEIPASS"))
            if (meipass / "dashboard.py").exists():
                return meipass
        return exe_dir

    return Path(__file__).resolve().parent


def start_streamlit(dashboard_path: Path) -> None:
    # Run Streamlit in-process to avoid recursive EXE spawning in frozen mode.
    global STREAMLIT_ERROR
    try:
        # Streamlit installs signal handlers, which is invalid outside main thread.
        st_bootstrap._set_up_signal_handler = lambda _server: None
        original_get_option = st_config.get_option

        def patched_get_option(key: str):
            if key == "global.developmentMode":
                return False
            if key == "server.headless":
                return True
            if key == "server.address":
                return HOST
            if key == "server.port":
                return PORT
            if key == "browser.serverAddress":
                return HOST
            if key == "browser.serverPort":
                return PORT
            if key == "browser.gatherUsageStats":
                return False
            return original_get_option(key)

        st_config.get_option = patched_get_option
        if getattr(sys, "frozen", False):
            bundled_static_dir = dashboard_path.parent / "streamlit" / "static"
            if bundled_static_dir.exists():
                st_file_util.get_static_dir = lambda: str(bundled_static_dir)
        st_bootstrap.run(
            str(dashboard_path),
            False,
            [],
            {},
        )
    except Exception as ex:
        STREAMLIT_ERROR = ex
        log_path = dashboard_path.parent / "launcher_debug.log"
        with open(log_path, "a", encoding="utf-8") as f:
            f.write("\n=== Streamlit thread exception ===\n")
            f.write(traceback.format_exc())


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
    t = threading.Thread(target=start_streamlit, args=(dashboard_path,), daemon=True, name="StreamlitServer")
    t.start()
    return t


def main() -> None:
    base_dir = get_base_path()
    streamlit_thread = launch_streamlit(base_dir)

    if not wait_for_port(HOST, PORT, STARTUP_TIMEOUT_SEC, streamlit_thread):
        hint = f" Streamlit thread error: {STREAMLIT_ERROR!r}" if STREAMLIT_ERROR is not None else ""
        raise RuntimeError("Streamlit server failed to start within timeout." + hint)

    webview.create_window(
        APP_TITLE,
        f"http://{HOST}:{PORT}",
        width=1600,
        height=950,
        min_size=(1100, 700),
        resizable=True,
        confirm_close=True,
    )

    # Keep GUI loop in foreground; process exits when window closes.
    webview.start()


if __name__ == "__main__":
    main()
