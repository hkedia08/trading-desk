<#
.SYNOPSIS
    Scheduled-task wrapper: runs `python -m trading_system <args>` with the right environment
    and appends all output to var\<env>\logs\task-<TaskName>.log.

.DESCRIPTION
    - Sets TS_ENV and TS_HOME (default: repository root).
    - Optionally loads a git-ignored .env file (KEY=VALUE lines, '#' comments). Variables that are
      already set in the process environment win over the file.
    - Exits with python's exit code (0 ok/skipped, 1 failed, 2 blocked, 3 config error) so
      Task Scheduler's "Last Run Result" reflects the outcome.
    Everything after the named parameters is passed to the CLI unchanged, e.g.
      run-task.ps1 -TaskName Tick -Environment paper scheduler --once

    Compatible with Windows PowerShell 5.1 and PowerShell 7.
#>
[CmdletBinding(PositionalBinding = $false)]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[A-Za-z0-9._-]+$')]
    [string]$TaskName,

    [ValidateSet('backtest', 'paper', 'sandbox', 'live')]
    [string]$Environment = 'paper',

    # Defaults to two levels above this script (the repository root).
    [string]$RepoRoot,

    [string]$PythonExe,

    # Defaults to <RepoRoot>\.env. Missing file is fine.
    [string]$EnvFile,

    # Rotate the task log when it exceeds this size; keeps 5 generations.
    [int]$MaxLogSizeMB = 10,

    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$CliArgs
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Import-DotEnv {
    param([Parameter(Mandatory = $true)][string]$Path)
    foreach ($raw in [System.IO.File]::ReadAllLines($Path)) {
        $line = $raw.Trim()
        if ($line.Length -eq 0 -or $line.StartsWith('#')) { continue }
        if ($line.StartsWith('export ')) { $line = $line.Substring(7).TrimStart() }
        $eq = $line.IndexOf('=')
        if ($eq -lt 1) { continue }
        $key = $line.Substring(0, $eq).Trim()
        $value = $line.Substring($eq + 1).Trim()
        if ($key -notmatch '^[A-Za-z_][A-Za-z0-9_]*$') { continue }
        if ($value.Length -ge 2 -and (($value.StartsWith('"') -and $value.EndsWith('"')) -or
                ($value.StartsWith("'") -and $value.EndsWith("'")))) {
            $value = $value.Substring(1, $value.Length - 2)
        }
        if ([string]::IsNullOrEmpty($value)) { continue }
        if ($null -eq [Environment]::GetEnvironmentVariable($key, 'Process')) {
            [Environment]::SetEnvironmentVariable($key, $value, 'Process')
        }
    }
}

function Invoke-LogRotation {
    param([string]$Path, [long]$MaxBytes, [int]$Keep = 5)
    if (-not (Test-Path -LiteralPath $Path)) { return }
    if ((Get-Item -LiteralPath $Path).Length -lt $MaxBytes) { return }
    for ($i = $Keep - 1; $i -ge 1; $i--) {
        $src = "$Path.$i"
        if (Test-Path -LiteralPath $src) { Move-Item -LiteralPath $src -Destination "$Path.$($i + 1)" -Force }
    }
    Move-Item -LiteralPath $Path -Destination "$Path.1" -Force
}

if (-not $RepoRoot) { $RepoRoot = Join-Path $PSScriptRoot '..\..' }
$RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path.TrimEnd('\')
if (-not $PythonExe) { $PythonExe = Join-Path $RepoRoot '.venv\Scripts\python.exe' }
if (-not $EnvFile) { $EnvFile = Join-Path $RepoRoot '.env' }

if (Test-Path -LiteralPath $EnvFile -PathType Leaf) { Import-DotEnv -Path $EnvFile }

# The task's -Environment is authoritative; TS_HOME from .env/process is respected.
$env:TS_ENV = $Environment
if (-not $env:TS_HOME) { $env:TS_HOME = $RepoRoot }
$env:PYTHONUNBUFFERED = '1'
$env:PYTHONIOENCODING = 'utf-8'

$home_ = $env:TS_HOME
if (-not [System.IO.Path]::IsPathRooted($home_)) { $home_ = Join-Path $RepoRoot $home_ }
$logDir = Join-Path $home_ "var\$Environment\logs"
New-Item -ItemType Directory -Path $logDir -Force | Out-Null
$logFile = Join-Path $logDir "task-$TaskName.log"
# A log held open by another process (editor, Get-Content -Wait, antivirus) must never skip the tick:
# rotation and even the log file itself are best effort.
$logWarnings = @()
try {
    Invoke-LogRotation -Path $logFile -MaxBytes ([long]$MaxLogSizeMB * 1MB)
}
catch {
    $logWarnings += "WARNING: log rotation skipped (file in use?): $($_.Exception.Message)"
}

$utf8 = New-Object System.Text.UTF8Encoding($false)
$writer = $null
try {
    $writer = New-Object System.IO.StreamWriter($logFile, $true, $utf8)
    $writer.AutoFlush = $true
}
catch {
    $writer = $null
    $logWarnings += "WARNING: cannot open $logFile ($($_.Exception.Message)); output goes to the console only"
}

function Write-TaskLog {
    param([string]$Message)
    if ($null -ne $writer) {
        try { $writer.WriteLine($Message) } catch { Write-Host "WARNING: task log write failed: $($_.Exception.Message)" }
    }
    Write-Host $Message
}

foreach ($warning in $logWarnings) { Write-TaskLog $warning }

$exitCode = 1
try {
    if (-not $CliArgs -or $CliArgs.Count -eq 0) { throw 'No trading_system CLI arguments were supplied.' }
    if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
        throw "Python interpreter not found: $PythonExe"
    }
    $stamp = (Get-Date).ToString('yyyy-MM-ddTHH:mm:sszzz')
    Write-TaskLog "===== $stamp START task=$TaskName env=$Environment args: $($CliArgs -join ' ')"

    Push-Location -LiteralPath $RepoRoot
    try {
        # Native stderr must not become a terminating error (Windows PowerShell 5.1).
        $ErrorActionPreference = 'Continue'
        & $PythonExe -m trading_system --env $Environment @CliArgs 2>&1 | ForEach-Object {
            if ($_ -is [System.Management.Automation.ErrorRecord]) { Write-TaskLog $_.Exception.Message }
            else { Write-TaskLog ([string]$_) }
        }
        $exitCode = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
    }
    finally {
        Pop-Location
    }
}
catch {
    Write-TaskLog "ERROR: $($_.Exception.Message)"
    $exitCode = 3
}
finally {
    $stamp = (Get-Date).ToString('yyyy-MM-ddTHH:mm:sszzz')
    Write-TaskLog "===== $stamp END task=$TaskName exit=$exitCode"
    if ($null -ne $writer) { $writer.Dispose() }
}

exit $exitCode
