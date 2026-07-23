@echo off
setlocal

cd /d %~dp0

set "PYTHON_CMD=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PYTHON_CMD=%~dp0.venv\Scripts\python.exe"
if exist "%~dp0..\..\..\..\..\.venv\Scripts\python.exe" set "PYTHON_CMD=%~dp0..\..\..\..\..\.venv\Scripts\python.exe"

echo [1/3] Verifying Streamlit...
"%PYTHON_CMD%" -c "import streamlit; print('Streamlit', streamlit.__version__)"
if errorlevel 1 goto :err

if not exist "%~dp0config\mobile_access.json" (
    echo.
    echo Mobile access is not configured yet.
    echo Run this once first:
    echo   "%PYTHON_CMD%" mobile_control_adapter.py --init
    echo.
    pause
    exit /b 1
)

set "NSE_RUNTIME_ROOT=%~dp0"
if exist "%~dp0dist\NSE_AI_Trading_Terminal\portable.flag" set "NSE_RUNTIME_ROOT=%~dp0dist\NSE_AI_Trading_Terminal"

echo Runtime root: %NSE_RUNTIME_ROOT%
echo [2/3] Starting mobile dashboard on 0.0.0.0:8600...
"%PYTHON_CMD%" -m streamlit run mobile_dashboard.py --server.address 0.0.0.0 --server.port 8600 --server.headless true
if errorlevel 1 goto :err

exit /b 0

:err
echo.
echo Mobile dashboard failed to start.
pause
exit /b 1
