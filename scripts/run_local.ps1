param(
    [string]$HostAddress = "127.0.0.1",
    [int]$Port = 8080,
    [switch]$SkipInstall
)

$ErrorActionPreference = "Stop"

$RootDir = Split-Path -Parent $PSScriptRoot
Push-Location -LiteralPath $RootDir
try {
    $VenvPython = Join-Path $RootDir ".venv\Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $VenvPython)) {
        if (Get-Command py -ErrorAction SilentlyContinue) {
            py -3.12 -m venv .venv 2>$null
            if ($LASTEXITCODE -ne 0) {
                py -3.11 -m venv .venv
            }
        } else {
            python -m venv .venv
        }
    }
    if (-not $SkipInstall) {
        & $VenvPython -m pip install -r requirements.txt
    }
    & $VenvPython -m uvicorn app.main:app --host $HostAddress --port $Port --reload
} finally {
    Pop-Location
}
