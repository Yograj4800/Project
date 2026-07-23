@echo off
setlocal

cd /d %~dp0

set "PYTHON_CMD=python"
if exist "%~dp0..\..\..\..\..\.venv\Scripts\python.exe" set "PYTHON_CMD=%~dp0..\..\..\..\..\.venv\Scripts\python.exe"

echo [1/5] Installing desktop dependencies...
"%PYTHON_CMD%" -m pip install -r requirements-desktop.txt
if errorlevel 1 goto :err

echo [2/5] Running Python build driver...
"%PYTHON_CMD%" build_desktop.py --mode release
if errorlevel 1 goto :err

echo [3/5] Build complete.
echo Run: %CD%\dist\NSE_AI_Trading_Terminal\NSE_AI_Trading_Terminal.exe
exit /b 0

:err
echo Build failed.
exit /b 1
