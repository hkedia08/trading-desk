<#
.SYNOPSIS
    Back up trading-system state (`python -m trading_system backup`) with retention.

.DESCRIPTION
    Thin wrapper over run-task.ps1 so the backup gets the same .env loading and logging
    (var\<env>\logs\task-TradingSystem-Backup.log). Retention values of 0 mean "use the
    [backup] section of the configuration" (defaults: keep_last=14, max_age_days=90).
    Archives are written to var\backups; copy them off the machine regularly.

.EXAMPLE
    .\backup.ps1 -KeepLast 30 -MaxAgeDays 180
#>
[CmdletBinding()]
param(
    [ValidateRange(0, 10000)][int]$KeepLast = 0,
    [ValidateRange(0, 36500)][int]$MaxAgeDays = 0,
    [ValidateSet('backtest', 'paper', 'sandbox', 'live')][string]$Environment = 'paper',
    # Defaults to two levels above this script (the repository root).
    [string]$RepoRoot,
    [string]$PythonExe,
    [string]$EnvFile,
    [string]$TaskName = 'TradingSystem-Backup'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if (-not $RepoRoot) { $RepoRoot = Join-Path $PSScriptRoot '..\..' }
$cliArgs = @('backup')
if ($KeepLast -gt 0) { $cliArgs += @('--keep-last', [string]$KeepLast) }
if ($MaxAgeDays -gt 0) { $cliArgs += @('--max-age-days', [string]$MaxAgeDays) }

$runTaskArgs = @{
    TaskName    = $TaskName
    Environment = $Environment
    RepoRoot    = $RepoRoot
    CliArgs     = $cliArgs
}
if ($PythonExe) { $runTaskArgs.PythonExe = $PythonExe }
if ($EnvFile) { $runTaskArgs.EnvFile = $EnvFile }

& (Join-Path $PSScriptRoot 'run-task.ps1') @runTaskArgs
exit $LASTEXITCODE
