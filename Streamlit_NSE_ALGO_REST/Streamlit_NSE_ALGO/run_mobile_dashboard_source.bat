@echo off
setlocal

cd /d "%~dp0"

set "PYTHON_CMD=python"
if exist "%~dp0.venv\Scripts\python.exe" set "PYTHON_CMD=%~dp0.venv\Scripts\python.exe"

set "NSE_RUNTIME_ROOT=%~dp0"

echo Runtime root: %NSE_RUNTIME_ROOT%
echo Starting mobile dashboard on port 8600...

"%PYTHON_CMD%" -m streamlit run mobile_dashboard.py ^
  --server.address 0.0.0.0 ^
  --server.port 8600 ^
  --server.headless true

pause