# Streamlit + pywebview desktop notes (V96d)

## Added files
- launcher.py
- .streamlit/config.toml
- requirements-desktop.txt
- build_desktop_debug.bat
- build_desktop_release.bat

## First run (prototype)
1. Create/activate venv.
2. Install: `pip install -r requirements-desktop.txt`
3. Run: `python launcher.py`

Expected:
- Streamlit starts on 127.0.0.1:8501 silently.
- Native pywebview window opens.
- Closing window terminates Streamlit subprocess.

## PyInstaller (recommended)
- Debug build (console): `build_desktop_debug.bat`
- Release build (windowed): `build_desktop_release.bat`

## Writable runtime path audit (current code)
Current app writes under project root:
- `data/trading_data.db` (SQLite)
- `logs/<date>/app.log` and other runtime logs
- token maps: `nse_tokens.json`, `nfo_tokens.json`

These are resolved from `api_helper.py` using `BASE_DIR = os.path.dirname(os.path.abspath(__file__))`.
In packaged EXE deployments, these should eventually move to AppData for reliable write permissions.

Recommended target root:
- `%LOCALAPPDATA%/NSE_AI_Trading_Terminal/`

Suggested subfolders:
- `data/`
- `logs/`
- `config/`
- `cache/`

Note: this pass intentionally does not modify strategy, alert, guardian, or rerender logic.
