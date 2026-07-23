# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all
from PyInstaller.utils.hooks import copy_metadata

datas = [('C:\\Users\\yogra\\AppData\\Roaming\\Python\\Python313\\site-packages\\streamlit\\static', 'streamlit/static'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\dashboard.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\api_helper.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\authority_engine.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\backtesting_metrics.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\desktop_logging.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\desktop_runtime.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\desktop_security.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\fo_strategies.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\launcher.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\market_cache.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\market_intelligence.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\mobile_control_adapter.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\mobile_dashboard.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\mobile_state_adapter.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\notifications.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\runtime_paths.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\strategies.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\trade_guardian.py', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\config.json', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\version.json', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\portable.flag', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\nfo_tokens.json', '.'), ('C:\\Users\\yogra\\OneDrive\\Documents\\HFT TERMINAL QT\\Streamlit\\Streamlit_NSE_ALGO_REST\\Streamlit_NSE_ALGO\\nse_tokens.json', '.')]
binaries = [('C:\\Program Files\\Python313\\DLLs\\select.pyd', '.')]
hiddenimports = ['select', 'SmartApi', 'pyotp']
datas += copy_metadata('streamlit')
tmp_ret = collect_all('streamlit')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('SmartApi')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]
tmp_ret = collect_all('pyotp')
datas += tmp_ret[0]; binaries += tmp_ret[1]; hiddenimports += tmp_ret[2]


a = Analysis(
    ['..\\..\\..\\launcher.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='NSE_AI_Trading_Terminal',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    contents_directory='_internal',
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='NSE_AI_Trading_Terminal',
)
