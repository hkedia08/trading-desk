<#
.SYNOPSIS
    Start the READ-ONLY trading dashboard on http://127.0.0.1:<Port>/ and open it in the browser.

.DESCRIPTION
    - Uses the repository's .venv (same interpreter as the scheduled tasks) unless -PythonExe is given.
    - Sets TS_ENV (default paper) and TS_HOME (default: repository root) like run-task.ps1, so the
      dashboard reads var\<env>\state and honest-test\ of this checkout.
    - If a dashboard is already answering on the port it just opens the browser.
    - The dashboard only binds 127.0.0.1, opens every database read-only and has no write routes:
      it can never place/cancel orders or change the kill switch.
    - -Install installs the pinned optional [ui] dependencies first (fastapi, uvicorn, Jinja2).
    - -Background starts the server in a hidden window and returns (log: %TEMP%\trading-dashboard-<env>.log).

    Optional, NOT done automatically: start the dashboard at logon with
        deploy\windows\register-dashboard-task.ps1
    (registers \TradingSystem\Dashboard; remove with -Unregister).

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File deploy\windows\open-dashboard.ps1
.EXAMPLE
    deploy\windows\open-dashboard.ps1 -Port 8790 -Background
#>
[CmdletBinding()]
param(
    [ValidateRange(1024, 65535)]
    [int]$Port = 8787,

    [ValidateSet('backtest', 'paper', 'sandbox', 'live')]
    [string]$Environment = 'paper',

    [string]$RepoRoot,

    [string]$PythonExe,

    [switch]$Install,

    [switch]$Background,

    [switch]$NoBrowser
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if (-not $RepoRoot) { $RepoRoot = Join-Path $PSScriptRoot '..\..' }
$RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path.TrimEnd('\')
if (-not $PythonExe) {
    $PythonExe = Join-Path $RepoRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) { $PythonExe = 'python' }
}
$url = "http://127.0.0.1:$Port/"

function Test-Dashboard {
    try {
        $r = Invoke-WebRequest -Uri "${url}healthz" -UseBasicParsing -TimeoutSec 2
        return ($r.StatusCode -eq 200 -and $r.Content -match 'trading-system-dashboard')
    }
    catch { return $false }
}

if (Test-Dashboard) {
    Write-Host "Dashboard already running at $url"
    if (-not $NoBrowser) { Start-Process $url }
    exit 0
}

$env:TS_ENV = $Environment
if (-not $env:TS_HOME) { $env:TS_HOME = $RepoRoot }
$env:PYTHONIOENCODING = 'utf-8'

Push-Location -LiteralPath $RepoRoot
try {
    if ($Install) {
        Write-Host 'Installing the pinned [ui] extra (fastapi, uvicorn, Jinja2) ...'
        & $PythonExe -m pip install --disable-pip-version-check -c requirements.lock -e '.[ui]'
        if ($LASTEXITCODE -ne 0) { throw "pip install failed ($LASTEXITCODE)" }
    }
    & $PythonExe -c 'import fastapi, uvicorn, jinja2' 2>$null
    if ($LASTEXITCODE -ne 0) {
        throw "Dashboard dependencies missing for $PythonExe. Re-run with -Install (pip install -c requirements.lock -e "".[ui]"")."
    }

    $cliArgs = @('-m', 'trading_system', '--env', $Environment, 'ui', '--port', "$Port", '--no-browser')
    if ($Background) {
        # Logged outside var\ so the dashboard never writes into the trading state tree.
        $log = Join-Path $env:TEMP "trading-dashboard-$Environment.log"
        $proc = Start-Process -FilePath $PythonExe -ArgumentList $cliArgs -WorkingDirectory $RepoRoot `
            -WindowStyle Hidden -RedirectStandardOutput $log -RedirectStandardError "$log.err" -PassThru
        for ($i = 0; $i -lt 40 -and -not (Test-Dashboard); $i++) { Start-Sleep -Milliseconds 250 }
        if (-not (Test-Dashboard)) { throw "Dashboard did not start (pid $($proc.Id)); see $log and $log.err" }
        Write-Host "Dashboard running in the background at $url (pid $($proc.Id)). Stop: Stop-Process -Id $($proc.Id)"
        if (-not $NoBrowser) { Start-Process $url }
    }
    else {
        if (-not $NoBrowser) {
            # Open the browser once the server answers; the server runs in this window (Ctrl+C stops it).
            Start-Job -ScriptBlock {
                param($u)
                for ($i = 0; $i -lt 60; $i++) {
                    try { Invoke-WebRequest -Uri "${u}healthz" -UseBasicParsing -TimeoutSec 1 | Out-Null; Start-Process $u; return }
                    catch { Start-Sleep -Milliseconds 250 }
                }
            } -ArgumentList $url | Out-Null
        }
        & $PythonExe @cliArgs
        exit $LASTEXITCODE
    }
}
finally {
    Pop-Location
}
