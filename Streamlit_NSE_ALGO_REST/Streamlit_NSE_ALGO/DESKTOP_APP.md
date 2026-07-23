# Desktop Production Hardening

## Architecture

The desktop app remains `Streamlit + pywebview + PyInstaller --onedir`.

- `launcher.py` owns the desktop lifecycle.
- `runtime_paths.py` is the single writable-path source of truth.
- `desktop_runtime.py` owns preflight checks, runtime state, single-instance protection, port selection, backups, and build validation.
- `desktop_logging.py` configures rotating logs.
- `desktop_security.py` stores broker credentials with Windows DPAPI at `config/broker_credentials.enc`.

## Portable Layout

The release is designed to run from its own writable folder:

```text
NSE_AI_Trading_Terminal/
|-- NSE_AI_Trading_Terminal.exe
|-- portable.flag
|-- _internal/
|-- data/
|   |-- trading_data.db
|   `-- backups/
|-- logs/
|-- config/
|-- cache/
|-- runtime/
|-- models/
`-- assets/
```

`portable.flag` keeps the runtime root at the EXE parent directory. The app still supports a non-portable fallback path model in `runtime_paths.py`, but this release is configured for portable mode.

## Runtime Path Model

- `APP_ROOT`: EXE parent directory when frozen in portable mode
- `DB_PATH`: `data/trading_data.db`
- `RUNTIME_STATE_PATH`: `runtime/runtime_state.json`
- `LOG_DIR`: `logs/`
- `CONFIG_DIR`: `config/`
- `CACHE_DIR`: `cache/`
- `BACKUP_DIR`: `data/backups/`

All writable runtime paths flow through `runtime_paths.py`.

## Startup Sequence

1. Acquire the Windows single-instance mutex.
2. Resolve the first free localhost port from `8501-8505`.
3. Restore runtime metadata and detect unclean shutdowns.
4. Run preflight checks for paths, writability, imports, SQLite quick-check, and 13-strategy registry shape.
5. Start Streamlit bound to `127.0.0.1`.
6. Open pywebview on the selected localhost URL.

## Shutdown Sequence

1. Warn if an active live position still exists.
2. Pause new alert registration where supported.
3. Persist runtime state and log shutdown metadata.
4. Stop live-feed resources and invalidate broker session state.
5. Stop guardians where supported.
6. Release the Windows mutex.

## Credential Security

- Broker credentials are no longer intended to ship via `.env`.
- The desktop UI exposes secure-save and clear actions for broker credentials.
- Broker secrets are encrypted with Windows DPAPI and stored at `config/broker_credentials.enc`.
- Development `.env` fallback remains source-mode only for non-frozen runs.

## Database Reliability

- Runtime DB path: `data/trading_data.db`
- Runtime state: `runtime/runtime_state.json`
- Backups: `data/backups/trading_data_YYYY-MM-DD_HHMMSS.db`
- Preflight runs `PRAGMA quick_check`
- SQLite connections are normalized through a shared busy-timeout wrapper

## Logging

Rotating log files are created under `logs/`:

- `api.log`
- `engine.log`
- `guardian.log`
- `alerts.log`
- `error.log`

## Watchdog and Recovery

- Existing broker/data freshness and breaker behavior is preserved.
- Desktop lifecycle hooks now expose runtime state, startup health, and recovery metadata.
- Full live broker/WebSocket/circuit-breaker recovery still requires live market validation.

## Build Process

- Debug build: `build_desktop_debug.bat`
- Release build: `build_desktop_release.bat`
- Post-build validation: `validate_desktop_build.py`
- Validation output: `dist/NSE_AI_Trading_Terminal/BUILD_VALIDATION.txt`

The builder uses a short temp PyInstaller work/dist/spec root and then stages the finished package back into the project `dist` folder. This avoids deep Windows path failures during `COLLECT`.

## Release Folder Structure

The packaged release currently lands in:

`dist/NSE_AI_Trading_Terminal/`

with:

- `NSE_AI_Trading_Terminal.exe`
- `portable.flag`
- `_internal/`
- `data/`
- `logs/`
- `config/`
- `cache/`
- `runtime/`
- `models/`
- `assets/`
- `BUILD_VALIDATION.txt`

## Files Excluded From Release

- `.env`
- plaintext broker credential files
- generated build logs
- source-side `build/`, `b/`, `d/`, `__pycache__/`
- temporary debug probes cleaned from the source tree

## Known Architectural Limits

- Live market, broker session recovery, WebSocket recovery orchestration, and Guardian live shutdown behavior still require live-session validation.
- The app keeps Streamlit UI logic intact; no trading-strategy formulas were intentionally changed.
- WAL mode was not force-enabled because existing concurrent access paths were preserved conservatively.

## Requirement Table

| Requirement | Files Changed | Implementation Method | Validation Performed | Status |
| --- | --- | --- | --- | --- |
| Central runtime path manager | `runtime_paths.py`, `api_helper.py`, `trade_guardian.py`, `launcher.py`, `notifications.py` | Added single-source runtime path module and moved DB/runtime/config/log roots to portable paths | Verified preflight success and confirmed shared `DB_PATH` in runtime checks | PASS |
| Credential security | `desktop_security.py`, `api_helper.py`, `dashboard.py`, build BAT files | Added Windows DPAPI secure store and sidebar save/clear actions; removed `.env` bundling | Code review and build-output inspection; no live broker login exercised with DPAPI credentials | PARTIAL |
| Single-instance behavior | `desktop_runtime.py`, `launcher.py` | Windows named mutex | Verified with two Python processes: first acquired mutex, second correctly returned `False` | PASS |
| Dynamic port behavior | `desktop_runtime.py`, `launcher.py` | Port scan over `8501-8505`, bind to `127.0.0.1` | Verified by occupying `8501` and observing fallback to `8502` | PASS |
| Controlled shutdown | `launcher.py`, `desktop_runtime.py`, `api_helper.py`, `dashboard.py` | Close warning, shutdown flag, best-effort lifecycle cleanup | Code-path validation only; full pywebview close flow not exercised interactively | PARTIAL |
| Startup preflight checks | `desktop_runtime.py`, `launcher.py` | Structured path/import/SQLite/strategy preflight | Executed preflight successfully, including `PRAGMA quick_check` and 13-strategy count | PASS |
| SQLite reliability | `api_helper.py`, `desktop_runtime.py` | Shared DB path, busy timeout wrapper, quick-check, startup backup | Verified shared DB path and preflight `quick_check`; WAL migration not enabled or live-concurrency-tested | PARTIAL |
| Database backup/recovery | `desktop_runtime.py`, `launcher.py` | Unclean-shutdown backup + retention helper | Recovery state persistence validated; backup path implemented but not exercised against an actual unclean app crash | PARTIAL |
| Centralized rotating logging | `desktop_logging.py`, `api_helper.py`, `dashboard.py`, `trade_guardian.py` | Rotating file handlers and module loggers | Logging initialized during runtime validations and build validation | PASS |
| Broker/WebSocket/data watchdog | existing runtime plus desktop integration | Preserved existing freshness/watchdog machinery and desktop lifecycle hooks | Not live-market validated | PARTIAL |
| Circuit-breaker recovery | existing runtime preserved | Existing breaker retained; no threshold changes; recovery remains bounded by current infrastructure | Not live-market validated | PARTIAL |
| Crash state recovery | `desktop_runtime.py`, `launcher.py`, `dashboard.py` | Runtime state file, unclean-shutdown detection, warning, backup hooks | Verified `mark_startup()` and `mark_shutdown()` persistence behavior | PASS |
| Startup/runtime performance | `launcher.py`, `dashboard.py` | Avoided new heavy eager loads; preserved existing structure | No benchmark or profiler run | PARTIAL |
| Version/build metadata | `version.json`, `launcher.py`, `dashboard.py` | Central metadata file and sidebar exposure | Verified file presence in source and packaged release | PASS |
| PyInstaller release hardening | `build_desktop.py`, build BAT files, spec file | Removed `.env` bundling, staged portable release root, added long-path-safe copyback | Debug and release builds completed successfully | PASS |
| Post-build validation | `validate_desktop_build.py`, `desktop_runtime.py`, `build_desktop.py` | Added release validation report generation | Executed successfully; `BUILD_VALIDATION.txt` generated | PASS |
| Source/release cleanup | source artifact set, build-script exclusions | Removed generated build/debug artifacts from source tree and kept runtime folders in release root | Cleanup executed in source tree; live `.env` intentionally retained in source only | PASS |
| Documentation | `DESKTOP_APP.md` | Added architecture and implementation report | File updated | PASS |
