<#
.SYNOPSIS
    Registers the trading-system Windows Scheduled Tasks for the current user.

.DESCRIPTION
    Tasks (all in -TaskFolder, default \TradingSystem\):
      TradingSystem-IN-Daily  run-daily --market IN --if-due
                              Mon-Fri 16:20 IST, catch-up Mon-Fri 18:30 IST, and at logon (+3 min).
      TradingSystem-US-Daily  run-daily --market US --if-due
                              Tue-Sat 02:05 IST (US EDT close+30m) and 03:05 IST (US EST close+30m),
                              and at logon (+8 min). One of the two clock triggers is always a no-op:
                              --if-due plus the idempotent SQLite run lock prevent double runs.
      TradingSystem-Backup    backup, daily 06:00 IST.
      TradingSystem-Health    health, every 30 min (only with -IncludeHealthTask).

    Every task runs deploy\windows\run-task.ps1, which loads <RepoRoot>\.env (optional, git-ignored),
    sets TS_ENV/TS_HOME and appends output to var\<env>\logs\task-<name>.log.
    Settings: MultipleInstances=IgnoreNew, StartWhenAvailable (missed runs start as soon as the PC is
    available), ExecutionTimeLimit (2h for daily runs), restart up to 2x every 10 min if the task
    fails to start. Note: Task Scheduler does not retry on a non-zero exit code; run-daily exit codes
    (1 failed, 2 blocked, 3 config) are visible as "Last Run Result" and in the task log.

    Logon type:
      Interactive (default) - no admin rights needed; tasks run only while you are logged on.
                              Missed runs are caught up at logon / via StartWhenAvailable.
      S4U                   - runs whether or not you are logged on, no password stored. Requires an
                              elevated shell to register; adds an at-startup trigger. S4U sessions
                              cannot read Windows Credential Manager, so put secrets in .env instead
                              of the keyring when using S4U.

    Trigger times are local wall-clock times and assume the machine's time zone is
    India Standard Time; the script refuses to continue otherwise unless -IgnoreTimeZone is given.

.EXAMPLE
    .\install-tasks.ps1 -WhatIf
.EXAMPLE
    .\install-tasks.ps1 -Environment paper -IncludeHealthTask
.EXAMPLE
    # elevated shell
    .\install-tasks.ps1 -LogonType S4U -WakeToRun
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    # Defaults to two levels above this script (the repository root).
    [string]$RepoRoot,

    [string]$PythonExe,

    [ValidateSet('backtest', 'paper', 'sandbox', 'live')]
    [string]$Environment = 'paper',

    [string]$TaskFolder = '\TradingSystem\',

    [ValidateSet('Interactive', 'S4U')]
    [string]$LogonType = 'Interactive',

    # PowerShell host used by the task action. Windows PowerShell 5.1 has a stable path on every
    # machine (works for S4U too); pass a pwsh.exe path to use PowerShell 7 instead.
    [string]$PowerShellExe = (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'),

    [switch]$IncludeHealthTask,

    # Heartbeats are only written by runs when using Task Scheduler (no long-running loop), so the
    # health threshold must span weekends: Fri 16:20 IST -> Tue 02:05 IST is ~58 h.
    [ValidateRange(15, 100000)]
    [int]$HealthMaxAgeMinutes = 4320,

    [ValidateRange(0, 10000)][int]$BackupKeepLast = 0,
    [ValidateRange(0, 36500)][int]$BackupMaxAgeDays = 0,

    [switch]$WakeToRun,
    [switch]$SkipValidation,
    [switch]$IgnoreTimeZone
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

Import-Module ScheduledTasks -ErrorAction Stop

# ----------------------------------------------------------------------------- inputs
if (-not $RepoRoot) { $RepoRoot = Join-Path $PSScriptRoot '..\..' }
$RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path.TrimEnd('\')
if (-not $PythonExe) { $PythonExe = Join-Path $RepoRoot '.venv\Scripts\python.exe' }
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    throw "Python interpreter not found at '$PythonExe'. Create the venv first: py -3.12 -m venv .venv; .venv\Scripts\python -m pip install .[keyring]"
}
$PythonExe = (Resolve-Path -LiteralPath $PythonExe).Path

if (-not (Test-Path -LiteralPath $PowerShellExe -PathType Leaf)) { throw "PowerShell host not found: $PowerShellExe" }

$runTask = Join-Path $PSScriptRoot 'run-task.ps1'
$backupScript = Join-Path $PSScriptRoot 'backup.ps1'
foreach ($p in @($runTask, $backupScript)) {
    if (-not (Test-Path -LiteralPath $p -PathType Leaf)) { throw "Missing helper script: $p" }
}

if (-not $TaskFolder.StartsWith('\')) { $TaskFolder = '\' + $TaskFolder }
if (-not $TaskFolder.EndsWith('\')) { $TaskFolder = $TaskFolder + '\' }

$tz = Get-TimeZone
if ($tz.Id -ne 'India Standard Time' -and -not $IgnoreTimeZone) {
    throw "Local time zone is '$($tz.Id)'. Trigger times are IST wall-clock times; set the machine to India Standard Time or rerun with -IgnoreTimeZone after adjusting the times."
}

$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$userId = $identity.Name
$isAdmin = (New-Object System.Security.Principal.WindowsPrincipal($identity)).IsInRole(
    [System.Security.Principal.WindowsBuiltInRole]::Administrator)
if ($LogonType -eq 'S4U' -and -not $isAdmin -and -not $WhatIfPreference) {
    throw 'LogonType S4U requires an elevated (Run as administrator) PowerShell session.'
}

# ----------------------------------------------------------------------------- validation
function Format-Arg([string]$Value) {
    if ($Value -match '[\s"]') { return '"' + ($Value -replace '"', '\"') + '"' }
    return $Value
}

$hostArgs = @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden')

& $PythonExe --version
if ($LASTEXITCODE -ne 0) { throw "'$PythonExe --version' failed with exit code $LASTEXITCODE" }

if ($SkipValidation) {
    Write-Warning 'Skipping `python -m trading_system config validate`.'
}
else {
    Write-Host "Validating configuration (env=$Environment) ..."
    # Child process: exercises the exact task invocation path without leaking env vars into this shell.
    # (No -WindowStyle Hidden here: it would hide the console window we are running in.)
    & $PowerShellExe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $runTask -TaskName 'install-validate' `
        -Environment $Environment -RepoRoot $RepoRoot -PythonExe $PythonExe config validate
    if ($LASTEXITCODE -ne 0) {
        throw "Configuration validation failed (exit $LASTEXITCODE). See var\$Environment\logs\task-install-validate.log"
    }
}

# ----------------------------------------------------------------------------- task definitions
function New-TaskAction {
    param([string]$Script, [string]$TaskName, [string[]]$ScriptArgs)
    $parts = @($hostArgs) + @('-File', (Format-Arg $Script), '-TaskName', $TaskName,
        '-Environment', $Environment, '-RepoRoot', (Format-Arg $RepoRoot),
        '-PythonExe', (Format-Arg $PythonExe)) + @($ScriptArgs | ForEach-Object { Format-Arg $_ })
    New-ScheduledTaskAction -Execute $PowerShellExe -Argument ($parts -join ' ') -WorkingDirectory $RepoRoot
}

function New-TaskSettings {
    param([TimeSpan]$TimeLimit)
    $s = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable `
        -ExecutionTimeLimit $TimeLimit -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 10) `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -WakeToRun:$WakeToRun
    return $s
}

function New-LogonTrigger([string]$Delay) {
    $t = New-ScheduledTaskTrigger -AtLogOn -User $userId
    $t.Delay = $Delay
    return $t
}

function New-StartupTrigger([string]$Delay) {
    $t = New-ScheduledTaskTrigger -AtStartup
    $t.Delay = $Delay
    return $t
}

# The cmdlets store StartBoundary in UTC ("synchronize across time zones"); rewrite it as local
# wall-clock time so the triggers mean IST and match the XML definitions in this folder.
function New-WeeklyTrigger([string[]]$Days, [string]$At) {
    $t = New-ScheduledTaskTrigger -Weekly -WeeksInterval 1 -DaysOfWeek $Days -At $At
    $t.StartBoundary = (Get-Date $At).ToString('yyyy-MM-ddTHH:mm:ss')
    return $t
}

function New-DailyTrigger([string]$At) {
    $t = New-ScheduledTaskTrigger -Daily -At $At
    $t.StartBoundary = (Get-Date $At).ToString('yyyy-MM-ddTHH:mm:ss')
    return $t
}

$weekdays = @('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday')
$usDays = @('Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday')

$inTriggers = @(
    (New-WeeklyTrigger $weekdays '16:20'),
    (New-WeeklyTrigger $weekdays '18:30'),
    (New-LogonTrigger 'PT3M')
)
$usTriggers = @(
    (New-WeeklyTrigger $usDays '02:05'),
    (New-WeeklyTrigger $usDays '03:05'),
    (New-LogonTrigger 'PT8M')
)
if ($LogonType -eq 'S4U') {
    $inTriggers += New-StartupTrigger 'PT5M'
    $usTriggers += New-StartupTrigger 'PT10M'
}

$backupArgs = @()
if ($BackupKeepLast -gt 0) { $backupArgs += @('-KeepLast', [string]$BackupKeepLast) }
if ($BackupMaxAgeDays -gt 0) { $backupArgs += @('-MaxAgeDays', [string]$BackupMaxAgeDays) }

$tasks = @(
    @{
        Name        = 'TradingSystem-IN-Daily'
        Description = "India (NSE) post-close daily run (env=$Environment). Idempotent: --if-due."
        Action      = New-TaskAction $runTask 'TradingSystem-IN-Daily' @('run-daily', '--market', 'IN', '--if-due')
        Triggers    = $inTriggers
        Settings    = New-TaskSettings (New-TimeSpan -Hours 2)
    },
    @{
        Name        = 'TradingSystem-US-Daily'
        Description = "US post-close daily run (env=$Environment); 02:05 IST in EDT, 03:05 IST in EST. Idempotent: --if-due."
        Action      = New-TaskAction $runTask 'TradingSystem-US-Daily' @('run-daily', '--market', 'US', '--if-due')
        Triggers    = $usTriggers
        Settings    = New-TaskSettings (New-TimeSpan -Hours 2)
    },
    @{
        Name        = 'TradingSystem-Backup'
        Description = "Daily state backup with retention (env=$Environment)."
        Action      = New-TaskAction $backupScript 'TradingSystem-Backup' $backupArgs
        Triggers    = @(New-DailyTrigger '06:00')
        Settings    = New-TaskSettings (New-TimeSpan -Hours 1)
    }
)
if ($IncludeHealthTask) {
    $start = (Get-Date).AddMinutes(5)
    $healthTrigger = New-ScheduledTaskTrigger -Once -At $start -RepetitionInterval (New-TimeSpan -Minutes 30)
    $healthTrigger.StartBoundary = $start.ToString('yyyy-MM-ddTHH:mm:ss')
    $tasks += @{
        Name        = 'TradingSystem-Health'
        Description = "Heartbeat freshness check every 30 min (max age $HealthMaxAgeMinutes min). Exit 1 = stale."
        Action      = New-TaskAction $runTask 'TradingSystem-Health' @('health', '--max-age-minutes', [string]$HealthMaxAgeMinutes)
        Triggers    = @($healthTrigger)
        Settings    = New-TaskSettings (New-TimeSpan -Minutes 10)
    }
}

$principalType = if ($LogonType -eq 'S4U') { 'S4U' } else { 'Interactive' }
$principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType $principalType -RunLevel Limited

# ----------------------------------------------------------------------------- register
foreach ($t in $tasks) {
    $fullName = "$TaskFolder$($t.Name)"
    $task = New-ScheduledTask -Action $t.Action -Trigger $t.Triggers -Settings $t.Settings `
        -Principal $principal -Description $t.Description
    if ($PSCmdlet.ShouldProcess($fullName, "Register scheduled task as $userId ($LogonType)")) {
        Register-ScheduledTask -TaskName $t.Name -TaskPath $TaskFolder -InputObject $task -Force | Out-Null
        Write-Host "Registered $fullName"
    }
    else {
        Write-Host "[WhatIf] $fullName"
        Write-Host "         $($t.Action.Execute) $($t.Action.Arguments)"
        foreach ($tr in $t.Triggers) {
            $kind = $tr.CimClass.CimClassName -replace '^MSFT_Task|Trigger$', ''
            Write-Host "         trigger: $kind $($tr.StartBoundary) $(if ($tr.PSObject.Properties['Delay'] -and $tr.Delay) { 'delay ' + $tr.Delay })"
        }
    }
}

if (-not $WhatIfPreference) {
    Get-ScheduledTask -TaskPath $TaskFolder | ForEach-Object {
        $info = $_ | Get-ScheduledTaskInfo
        [pscustomobject]@{ Task = $_.TaskName; State = $_.State; NextRun = $info.NextRunTime }
    } | Format-Table -AutoSize
    Write-Host "Logs: $(Join-Path $RepoRoot "var\$Environment\logs")\task-<name>.log"
    Write-Host "Test now: Start-ScheduledTask -TaskPath '$TaskFolder' -TaskName 'TradingSystem-IN-Daily'"
}
