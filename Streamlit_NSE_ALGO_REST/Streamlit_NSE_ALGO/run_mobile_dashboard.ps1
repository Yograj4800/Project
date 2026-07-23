$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$python = "python"
if (Test-Path "$PSScriptRoot\.venv\Scripts\python.exe") {
    $python = "$PSScriptRoot\.venv\Scripts\python.exe"
} elseif (Test-Path "$PSScriptRoot\..\..\..\..\..\.venv\Scripts\python.exe") {
    $python = "$PSScriptRoot\..\..\..\..\..\.venv\Scripts\python.exe"
}

Write-Host "[1/3] Verifying Streamlit..."
& $python -c "import streamlit; print('Streamlit', streamlit.__version__)"

if (-not (Test-Path "$PSScriptRoot\config\mobile_access.json")) {
    Write-Host ""
    Write-Host "Mobile access is not configured yet."
    Write-Host "Run this once first:"
    Write-Host "  $python mobile_control_adapter.py --init"
    exit 1
}

$env:NSE_RUNTIME_ROOT = $PSScriptRoot
if (Test-Path "$PSScriptRoot\dist\NSE_AI_Trading_Terminal\portable.flag") {
    $env:NSE_RUNTIME_ROOT = "$PSScriptRoot\dist\NSE_AI_Trading_Terminal"
}

Write-Host "Runtime root: $env:NSE_RUNTIME_ROOT"
Write-Host "[2/3] Starting mobile dashboard on 0.0.0.0:8600..."
& $python -m streamlit run mobile_dashboard.py --server.address 0.0.0.0 --server.port 8600 --server.headless true
