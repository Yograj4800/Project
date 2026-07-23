# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

from PyInstaller.utils.hooks import collect_all
from PyInstaller.utils.hooks import copy_metadata

root = Path(__file__).resolve().parent

streamlit_static = []
try:
    import streamlit.file_util

    streamlit_static = [(streamlit.file_util.get_static_dir(), "streamlit/static")]
except Exception:
    streamlit_static = []

datas = list(streamlit_static)
binaries = []
hiddenimports = ["select", "SmartApi", "pyotp"]

for name in (
    "dashboard.py",
    "api_helper.py",
    "authority_engine.py",
    "backtesting_metrics.py",
    "desktop_logging.py",
    "desktop_runtime.py",
    "desktop_security.py",
    "fo_strategies.py",
    "launcher.py",
    "market_cache.py",
    "market_intelligence.py",
    "mobile_control_adapter.py",
    "mobile_dashboard.py",
    "mobile_state_adapter.py",
    "notifications.py",
    "runtime_paths.py",
    "strategies.py",
    "trade_guardian.py",
    "config.json",
    "version.json",
    "portable.flag",
    "nfo_tokens.json",
    "nse_tokens.json",
):
    datas.append((str(root / name), "."))

datas += copy_metadata("streamlit")
for package_name in ("streamlit", "SmartApi", "pyotp"):
    pkg_datas, pkg_binaries, pkg_hiddenimports = collect_all(package_name)
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hiddenimports

a = Analysis(
    ["launcher.py"],
    pathex=[str(root)],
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
    name="NSE_AI_Trading_Terminal",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="NSE_AI_Trading_Terminal",
)
