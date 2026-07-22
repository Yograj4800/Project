@echo off
setlocal

cd /d %~dp0

set "PYTHON_CMD=python"
if exist "%~dp0..\..\..\..\..\.venv\Scripts\python.exe" set "PYTHON_CMD=%~dp0..\..\..\..\..\.venv\Scripts\python.exe"

set DIST_DIR=C:\Temp\hftdist
set WORK_DIR=C:\Temp\hftbuild
set SPEC_DIR=C:\Temp\hftspec
set "PROJECT_DIST_DIR=%CD%\dist"
set "PROJECT_BUILD_DIR=%PROJECT_DIST_DIR%\NSE_AI_Trading_Terminal"

set "SELECT_PYD_FILE=%TEMP%\select_pyd_path.txt"
"%PYTHON_CMD%" -c "import select; print(select.__file__)" > "%SELECT_PYD_FILE%"
set /p SELECT_PYD=<"%SELECT_PYD_FILE%"
set "STREAMLIT_STATIC_FILE=%TEMP%\streamlit_static_path.txt"
"%PYTHON_CMD%" -c "import streamlit.file_util; print(streamlit.file_util.get_static_dir())" > "%STREAMLIT_STATIC_FILE%"
set /p STREAMLIT_STATIC_DIR=<"%STREAMLIT_STATIC_FILE%"
set "ENV_FILE=%CD%\.env"
if not exist "%ENV_FILE%" (
  set "ENV_FILE=%TEMP%\empty_desktop_env.txt"
  type nul > "%ENV_FILE%"
)

if not exist "%DIST_DIR%" mkdir "%DIST_DIR%"
if not exist "%WORK_DIR%" mkdir "%WORK_DIR%"
if not exist "%SPEC_DIR%" mkdir "%SPEC_DIR%"

if not exist assets\app.ico (
  echo Warning: assets\app.ico not found. Building without icon.
  "%PYTHON_CMD%" -m PyInstaller --noconfirm --clean --onedir --windowed ^
    --distpath "%DIST_DIR%" --workpath "%WORK_DIR%" --specpath "%SPEC_DIR%" ^
    --name "NSE_AI_Trading_Terminal" ^
    --hidden-import select --hidden-import SmartApi --hidden-import pyotp ^
    --copy-metadata streamlit --collect-all streamlit --collect-all SmartApi --collect-all pyotp ^
    --add-binary "%SELECT_PYD%;." ^
    --add-data "%STREAMLIT_STATIC_DIR%;streamlit/static" ^
    --add-data "%ENV_FILE%;." ^
    --add-data "%CD%\dashboard.py;." ^
    --add-data "%CD%\api_helper.py;." ^
    --add-data "%CD%\backtesting_metrics.py;." ^
    --add-data "%CD%\fo_strategies.py;." ^
    --add-data "%CD%\market_cache.py;." ^
    --add-data "%CD%\market_intelligence.py;." ^
    --add-data "%CD%\notifications.py;." ^
    --add-data "%CD%\strategies.py;." ^
    --add-data "%CD%\trade_guardian.py;." ^
    --add-data "%CD%\config.json;." ^
    --add-data "%CD%\nfo_tokens.json;." ^
    --add-data "%CD%\nse_tokens.json;." ^
    launcher.py
) else (
  "%PYTHON_CMD%" -m PyInstaller --noconfirm --clean --onedir --windowed --icon=assets\app.ico ^
    --distpath "%DIST_DIR%" --workpath "%WORK_DIR%" --specpath "%SPEC_DIR%" ^
    --name "NSE_AI_Trading_Terminal" ^
    --hidden-import select --hidden-import SmartApi --hidden-import pyotp ^
    --copy-metadata streamlit --collect-all streamlit --collect-all SmartApi --collect-all pyotp ^
    --add-binary "%SELECT_PYD%;." ^
    --add-data "%STREAMLIT_STATIC_DIR%;streamlit/static" ^
    --add-data "%ENV_FILE%;." ^
    --add-data "%CD%\dashboard.py;." ^
    --add-data "%CD%\api_helper.py;." ^
    --add-data "%CD%\backtesting_metrics.py;." ^
    --add-data "%CD%\fo_strategies.py;." ^
    --add-data "%CD%\market_cache.py;." ^
    --add-data "%CD%\market_intelligence.py;." ^
    --add-data "%CD%\notifications.py;." ^
    --add-data "%CD%\strategies.py;." ^
    --add-data "%CD%\trade_guardian.py;." ^
    --add-data "%CD%\config.json;." ^
    --add-data "%CD%\nfo_tokens.json;." ^
    --add-data "%CD%\nse_tokens.json;." ^
    launcher.py
)

if errorlevel 1 (
  echo Build failed.
  exit /b 1
)

echo Copying build back to project dist folder...
if not exist "%PROJECT_DIST_DIR%" mkdir "%PROJECT_DIST_DIR%"
if exist "%PROJECT_BUILD_DIR%" rmdir /s /q "%PROJECT_BUILD_DIR%"
xcopy "%DIST_DIR%\NSE_AI_Trading_Terminal" "%PROJECT_BUILD_DIR%\" /E /I /Y >nul
if errorlevel 1 (
  echo Failed to copy build back to project folder.
  exit /b 1
)

echo Build complete.
echo Temp build: %DIST_DIR%\NSE_AI_Trading_Terminal\NSE_AI_Trading_Terminal.exe
echo Project build: %PROJECT_BUILD_DIR%\NSE_AI_Trading_Terminal.exe
exit /b 0
