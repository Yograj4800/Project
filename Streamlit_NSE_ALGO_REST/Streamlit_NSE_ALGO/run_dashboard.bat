@echo off
setlocal EnableDelayedExpansion
title HFT Pro Terminal

echo.
echo ============================================================
echo   HFT Pro Terminal — AngelOne Algo Dashboard
echo ============================================================
echo.

set "APP_DIR=%~dp0"
pushd "%APP_DIR%"

REM ── Kill Windows system proxy (fixes ProxyError / WinError 10061) ────────────
REM A leftover proxy at 127.0.0.1:9 in IE/system settings blocks Angel One API.
SET HTTP_PROXY=
SET HTTPS_PROXY=
SET http_proxy=
SET https_proxy=
SET ALL_PROXY=
SET all_proxy=
SET NO_PROXY=*
SET no_proxy=*
echo [0/4] Proxy environment cleared (NO_PROXY=*)

REM Also clear Windows Internet Settings proxy from registry permanently
REM (This is the source: HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings)
reg add "HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings" /v ProxyEnable /t REG_DWORD /d 0 /f >nul 2>&1
reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings" /v ProxyServer /f >nul 2>&1
reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings" /v ProxyOverride /f >nul 2>&1
echo        Registry proxy disabled.
echo.

REM ── Step 1: Clear stale bytecode cache (IMPORTANT — prevents old .pyc loading) ──
echo [1/4] Clearing Python bytecode cache...
if exist "__pycache__" (
    rmdir /s /q "__pycache__"
    echo        Done.
) else (
    echo        Already clean.
)
echo.

REM ── Step 2: Install / upgrade dependencies ──────────────────────────────────
echo [2/4] Installing dependencies...
py -m pip install smartapi-python pyotp logzero websocket-client python-dotenv streamlit pandas numpy plotly --quiet --upgrade
if !errorlevel! neq 0 (
    echo.
    echo  WARNING: pip install had issues. Trying individual installs...
    py -m pip install smartapi-python --quiet
    py -m pip install pyotp --quiet
)
echo.

REM ── Step 3: Verify critical packages ────────────────────────────────────────
echo [3/4] Verifying critical packages...
py -c "from SmartApi import SmartConnect; print('  SmartApi: OK')"
if !errorlevel! neq 0 (
    echo.
    echo  ============================================================
    echo  ERROR: smartapi-python still not found after install!
    echo  ============================================================
    echo  Try manually:
    echo    pip install smartapi-python
    echo    pip install smartapi-python --no-cache-dir
    echo  ============================================================
    echo.
    pause
    exit /b 1
)

py -c "import pyotp; print('  pyotp:    OK')"
if !errorlevel! neq 0 (
    echo  ERROR: pyotp not found. Run: pip install pyotp
    pause
    exit /b 1
)
echo.

REM ── Step 4: Run connection test first ───────────────────────────────────────
echo [4/4] Testing API connection...
py test_connection.py
echo.
echo  ─────────────────────────────────────────────────────────────
echo  If test passed (shown above), press any key to launch dashboard.
echo  If test FAILED, fix the error shown above first.
echo  ─────────────────────────────────────────────────────────────
pause

echo.
echo  Starting Streamlit dashboard...
echo.
REM Keep cached ForwardMsgs alive across this app's frequent fragment refreshes
REM and full reruns. Streamlit's default expiry of 2 completed runs can trigger
REM desktop/websocket "Cached ForwardMsg MISS" transport popups in this app.
py -m streamlit run dashboard.py --global.maxCachedMessageAge 120

popd
