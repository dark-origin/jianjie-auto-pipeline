[CmdletBinding()]
param(
    [string]$HostAddress = "127.0.0.1",
    [ValidateRange(1, 65535)]
    [int]$Port = 8300,
    [switch]$SkipInstall
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$Requirements = Join-Path $ProjectRoot "requirements.txt"
$Config = Join-Path $ProjectRoot "config.toml"

Set-Location $ProjectRoot

if (-not (Test-Path $Python)) {
    Write-Host "Creating virtual environment..."
    $PyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($PyLauncher) {
        & py -3.10 -m venv .venv
    } else {
        $PythonCommand = Get-Command python -ErrorAction SilentlyContinue
        if (-not $PythonCommand) {
            throw "Python 3.10+ was not found. Install Python and retry."
        }
        & python -m venv .venv
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to create .venv (exit code $LASTEXITCODE)."
    }
}

if (-not $SkipInstall) {
    Write-Host "Installing project dependencies..."
    & $Python -m pip install -r $Requirements
    if ($LASTEXITCODE -ne 0) {
        throw "Dependency installation failed (exit code $LASTEXITCODE)."
    }
}

if (-not $env:HOOK_CONFIG) {
    $env:HOOK_CONFIG = $Config
}

Write-Host "Starting webhook service at http://${HostAddress}:$Port"
Write-Host "Health endpoint: http://${HostAddress}:$Port/health"
& $Python -m uvicorn app.main:app --host $HostAddress --port $Port
exit $LASTEXITCODE
