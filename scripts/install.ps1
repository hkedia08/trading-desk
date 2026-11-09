<#
.SYNOPSIS
    One-command install: venv + dependencies + config check + the single scheduled Tick task.

.DESCRIPTION
    After this script, nothing has to be changed or run by hand: the \TradingSystem\Tick task runs
    `python -m trading_system scheduler --once` every 15 minutes and at logon/resume. Each tick decides
    from the exchange calendars what is due (India 19:00 IST, U.S. 09:00 IST; U.S. DST is automatic),
    catches up after sleep, never double-submits, and runs the maintenance jobs (missed-run alerts,
    backups with rotation, disk space, calendar/rate refresh, daily heartbeat).

    Steps (idempotent; re-run any time, e.g. after `git pull`):
      1. create .venv with Python >= 3.12 if missing
      2. pip install -c requirements.lock -e ".[dev]"  (or ".[keyring]" with -NoDev); pinned, tested versions
      3. python -m trading_system config validate
      4. create the var\<env>\ state/log/report/backup directories
      5. register \TradingSystem\Tick (deploy\windows\install-tasks.ps1; removes legacy per-market tasks)
      6. run one tick as a smoke test and print `status`

    Safety: the environment is paper by default and this installer cannot select live. Live trading
    requires a deliberate, separate configuration (see docs/ops.md) and is never enabled here.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\install.ps1
.EXAMPLE
    .\scripts\install.ps1 -NoDev -SkipSmokeTest
#>
[CmdletBinding()]
param(
    [ValidateSet('paper', 'sandbox', 'backtest')]
    [string]$Environment = 'paper',

    # Base interpreter used to create .venv (default: `py -3.12`, then `python` on PATH).
    [string]$Python,

    [switch]$NoDev,
    [switch]$SkipTask,
    [switch]$SkipSmokeTest,
    [switch]$WakeToRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path.TrimEnd('\')
$venvPython = Join-Path $repo '.venv\Scripts\python.exe'
$runTask = Join-Path $repo 'deploy\windows\run-task.ps1'
$psHost = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'

function Write-Step([string]$Text) { Write-Host "==> $Text" -ForegroundColor Cyan }

function Invoke-Checked {
    param([string]$Exe, [string[]]$Arguments, [string]$What)
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$What failed (exit $LASTEXITCODE)" }
}

function Test-Python312([string[]]$Command) {
    try {
        $exe = $Command[0]
        $rest = @()
        if ($Command.Count -gt 1) { $rest = $Command[1..($Command.Count - 1)] }
        $out = & $exe @rest -c 'import sys; print(int(sys.version_info >= (3, 12)))' 2>$null
        return ($LASTEXITCODE -eq 0 -and "$out".Trim() -eq '1')
    }
    catch { return $false }
}

$savedEnv = @{ TS_ENV = $env:TS_ENV; TS_HOME = $env:TS_HOME }
Push-Location -LiteralPath $repo
try {
    # ------------------------------------------------------------------------- 1. venv
    if (Test-Path -LiteralPath $venvPython -PathType Leaf) {
        Write-Step "Using existing virtual environment $venvPython"
    }
    else {
        $candidates = @()
        if ($Python) { $candidates += , @($Python) }
        else { $candidates += , @('py', '-3.12'); $candidates += , @('python') }
        $base = $null
        foreach ($c in $candidates) { if (Test-Python312 $c) { $base = $c; break } }
        if ($null -eq $base) { throw 'Python >= 3.12 not found. Install it (https://www.python.org/downloads/) or pass -Python <path>.' }
        Write-Step "Creating .venv with $($base -join ' ')"
        $baseExe = $base[0]
        $baseArgs = @()
        if ($base.Count -gt 1) { $baseArgs = $base[1..($base.Count - 1)] }
        Invoke-Checked $baseExe ($baseArgs + @('-m', 'venv', (Join-Path $repo '.venv'))) 'venv creation'
    }

    # ------------------------------------------------------------------------- 2. dependencies
    $extra = if ($NoDev) { '.[keyring]' } else { '.[dev]' }
    $lock = Join-Path $repo 'requirements.lock'
    if (-not (Test-Path -LiteralPath $lock -PathType Leaf)) { throw "$lock not found (pinned, tested versions)" }
    Write-Step "pip install -c requirements.lock -e `"$extra`""
    Invoke-Checked $venvPython @('-m', 'pip', 'install', '--disable-pip-version-check', '--quiet', '--upgrade', 'pip') 'pip upgrade'
    Invoke-Checked $venvPython @('-m', 'pip', 'install', '--disable-pip-version-check', '--quiet', '-c', $lock, '-e', $extra) 'pip install'

    # ------------------------------------------------------------------------- 3./4. config + dirs
    $env:TS_ENV = $Environment
    if (-not $env:TS_HOME) { $env:TS_HOME = $repo }
    Write-Step "Validating configuration (env=$Environment)"
    Invoke-Checked $venvPython @('-m', 'trading_system', '--env', $Environment, 'config', 'validate') 'config validate'
    Write-Step 'Creating var directories'
    Invoke-Checked $venvPython @('-c', "from trading_system.ops.config import ensure_dirs, load_settings; s = load_settings('$Environment'); ensure_dirs(s); print(s.paths.state_dir.parent)") 'directory setup'

    # ------------------------------------------------------------------------- 5. scheduled task
    if ($SkipTask) {
        Write-Warning 'Skipping scheduled task registration (-SkipTask): nothing will run automatically.'
    }
    else {
        Write-Step 'Registering the \TradingSystem\Tick scheduled task'
        $taskArgs = @{ Environment = $Environment; RepoRoot = $repo; PythonExe = $venvPython; SkipValidation = $true }
        if ($WakeToRun) { $taskArgs.WakeToRun = $true }
        & (Join-Path $repo 'deploy\windows\install-tasks.ps1') @taskArgs
    }

    # ------------------------------------------------------------------------- 6. smoke test
    if (-not $SkipSmokeTest) {
        Write-Step 'Smoke test: one scheduler tick (same path as the task; log var\<env>\logs\task-install-smoke.log)'
        & $psHost -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $runTask -TaskName 'install-smoke' `
            -Environment $Environment -RepoRoot $repo -PythonExe $venvPython scheduler --once
        if ($LASTEXITCODE -ne 0) { throw "Smoke-test tick failed (exit $LASTEXITCODE); see var\$Environment\logs\task-install-smoke.log" }
    }
    Write-Step 'Status'
    & $venvPython -m trading_system --env $Environment status
    Write-Host ''
    Write-Host "Installed ($Environment). Nothing else to do: the Tick task runs every 15 minutes." -ForegroundColor Green
    Write-Host 'Optional: notifications (email/webhook) in a config file + secrets in .env or the keyring; see docs/ops.md.'
}
finally {
    Pop-Location
    $env:TS_ENV = $savedEnv.TS_ENV
    $env:TS_HOME = $savedEnv.TS_HOME
}
