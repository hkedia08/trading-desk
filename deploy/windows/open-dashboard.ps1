<#
.SYNOPSIS
    Start the READ-ONLY trading dashboard on http://127.0.0.1:<Port>/ and open it in the browser.

.DESCRIPTION
    - Uses the repository's .venv (same interpreter as the scheduled tasks) unless -PythonExe is given.
    - Optionally loads a git-ignored .env file (via common.ps1's Import-DotEnv) and sets TS_ENV
      (default paper) and TS_HOME (default: repository root) like run-task.ps1, so the dashboard reads
      the same TS_HOME / TS_CONFIG_FILE overrides and var\<env>\state tree, plus research forward tests
      from [paths] research_dir (default ..\trading-research\honest-test; shown as a dash when missing).
    - If a dashboard is already answering on the port it just opens the browser. If the port is held by a
      hung dashboard of this system (/healthz fails 3 times) it is stopped and restarted; any other
      program on the port is never touched (error instead).
    - The dashboard only binds 127.0.0.1, opens every database read-only and has no write routes:
      it can never place/cancel orders or change the kill switch.
    - -Install installs the pinned optional [ui] dependencies first (fastapi, uvicorn, Jinja2).
    - -Background starts the server in a hidden window and returns (log: %TEMP%\trading-dashboard-<env>.log).

    Optional, NOT done automatically: keep the dashboard running (logon, resume from sleep, 5-minute
    watchdog) with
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

    [ValidateSet('backtest', 'paper', 'live')]
    [string]$Environment = 'paper',

    [string]$RepoRoot,

    [string]$PythonExe,

    # Defaults to <RepoRoot>\.env. Missing file is fine.
    [string]$EnvFile,

    [switch]$Install,

    [switch]$Background,

    [switch]$NoBrowser
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot 'common.ps1')

if (-not $RepoRoot) { $RepoRoot = Join-Path $PSScriptRoot '..\..' }
$RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path.TrimEnd('\')
if (-not $PythonExe) {
    $PythonExe = Join-Path $RepoRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) { $PythonExe = 'python' }
}
if (-not $EnvFile) { $EnvFile = Join-Path $RepoRoot '.env' }
$url = "http://127.0.0.1:$Port/"

function Test-Dashboard {
    param([int]$Attempts = 1, [int]$TimeoutSec = 2)
    for ($i = 0; $i -lt $Attempts; $i++) {
        try {
            $r = Invoke-WebRequest -Uri "${url}healthz" -UseBasicParsing -TimeoutSec $TimeoutSec
            if ($r.StatusCode -eq 200 -and $r.Content -match 'trading-system-dashboard') { return $true }
        }
        catch { }
        if ($i -lt $Attempts - 1) { Start-Sleep -Seconds 2 }
    }
    return $false
}

function Get-PortListenerPid {
    # Match the bound socket by RemotePort 0 rather than -State Listen: some Windows builds (seen on 11 ARM64)
    # report the listening socket of a running server with another state.
    $conn = Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue |
        Where-Object { $_.RemotePort -eq 0 -and $_.OwningProcess -gt 0 } | Select-Object -First 1
    if ($conn) { return [int]$conn.OwningProcess }
    return $null
}

function Test-OurDashboardProcess([int]$ProcessId) {
    $p = Get-CimInstance Win32_Process -Filter "ProcessId=$ProcessId" -ErrorAction SilentlyContinue
    if (-not $p -or -not $p.CommandLine) { return $false }
    return ($p.CommandLine -match '-m\s+trading_system\b' -and $p.CommandLine -match '\sui\s' -and
            $p.CommandLine -match "--port\s+$Port(\s|$)")
}

function Stop-HungDashboard {
    # The port is held but /healthz does not answer: restart it only if it is THIS system's dashboard
    # (python -m trading_system ... ui --port <Port>); never touch any other process.
    $listener = Get-PortListenerPid
    if ($null -eq $listener) { return }
    if (-not (Test-OurDashboardProcess $listener)) {
        throw "Port $Port is in use by another program (pid $listener) that is not the trading dashboard; choose -Port."
    }
    $victims = @($listener)
    $parent = (Get-CimInstance Win32_Process -Filter "ProcessId=$listener" -ErrorAction SilentlyContinue).ParentProcessId
    if ($parent -and (Test-OurDashboardProcess ([int]$parent))) { $victims += [int]$parent }  # venv launcher
    foreach ($id in $victims) {
        Write-Host "Dashboard on port $Port is not answering /healthz; stopping hung dashboard pid $id"
        Stop-Process -Id $id -Force -ErrorAction SilentlyContinue
    }
    foreach ($id in $victims) { Wait-Process -Id $id -Timeout 15 -ErrorAction SilentlyContinue }
}

if (Test-Dashboard -Attempts 3 -TimeoutSec 5) {
    Write-Host "Dashboard already running at $url"
    if (-not $NoBrowser) { Start-Process $url }
    exit 0
}
Stop-HungDashboard

if (Test-Path -LiteralPath $EnvFile -PathType Leaf) { Import-DotEnv -Path $EnvFile }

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
        $log = Join-Path $env:TEMP $(if ($Port -eq 8787) { "trading-dashboard-$Environment.log" }
                                     else { "trading-dashboard-$Environment-$Port.log" })
        $proc = Start-Process -FilePath $PythonExe -ArgumentList $cliArgs -WorkingDirectory $RepoRoot `
            -WindowStyle Hidden -RedirectStandardOutput $log -RedirectStandardError "$log.err" -PassThru
        for ($i = 0; $i -lt 60 -and -not $proc.HasExited -and -not (Test-Dashboard); $i++) { Start-Sleep -Milliseconds 500 }
        if (-not (Test-Dashboard -Attempts 2)) { throw "Dashboard did not start (pid $($proc.Id)); see $log and $log.err" }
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
