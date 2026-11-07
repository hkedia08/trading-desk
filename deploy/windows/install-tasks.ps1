<#
.SYNOPSIS
    Registers the single trading-system scheduled task \TradingSystem\Tick for the current user.

.DESCRIPTION
    One task, no per-market times:
      Tick   python -m trading_system scheduler --once
             every 15 minutes, at logon (+2 min), on resume from sleep (+1 min; System log,
             Microsoft-Windows-Power-Troubleshooter EventID 1) and at startup (+3 min, elevated shells only).

    Each tick decides from the exchange calendars what is due: IN after 19:00 IST (catch-up until 08:00),
    US after 09:00 IST (catch-up until 18:00), plus the maintenance jobs (missed-run alerts, backups with
    rotation, disk space, calendar/rate refresh, daily heartbeat). Ticks are idempotent (SQLite run lock):
    a session runs once, catches up after sleep within its window and is never re-submitted automatically.
    Trigger times therefore do not matter and the machine may use any time zone; U.S. DST needs nothing.

    The task is rendered from TradingSystem-Tick.xml and runs deploy\windows\run-task.ps1, which loads
    <RepoRoot>\.env (optional, git-ignored), sets TS_ENV/TS_HOME and appends output to
    var\<env>\logs\task-Tick.log. Settings: MultipleInstances=IgnoreNew, StartWhenAvailable,
    ExecutionTimeLimit 2h, runs on battery. The action is wrapped in `conhost.exe --headless` so no console
    window flashes every 15 minutes (use -ShowConsole to disable).

    Legacy tasks from earlier versions (TradingSystem-IN-Daily, -US-Daily, -Backup, -Health) are removed:
    backups are now a maintenance job of the tick.

    Logon type:
      Interactive (default) - no admin rights needed; runs while you are logged on (laptop). Missed runs
                              are caught up on logon / resume / StartWhenAvailable, or alerted as missed.
      S4U                   - runs whether or not you are logged on; needs an elevated shell. S4U cannot
                              read Windows Credential Manager: put secrets in .env instead of the keyring.

    This script never changes the trading environment beyond -Environment (default paper) and never
    enables live trading.

.EXAMPLE
    .\install-tasks.ps1 -WhatIf
.EXAMPLE
    .\install-tasks.ps1                      # paper, current user
.EXAMPLE
    # elevated shell: also run at startup without logon, wake the PC for ticks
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

    [string]$TaskName = 'Tick',

    [ValidateSet('Interactive', 'S4U')]
    [string]$LogonType = 'Interactive',

    [ValidateRange(5, 60)]
    [int]$IntervalMinutes = 15,

    # PowerShell host used by the task action. Windows PowerShell 5.1 has a stable path on every machine.
    [string]$PowerShellExe = (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'),

    [switch]$ShowConsole,
    [switch]$WakeToRun,
    [switch]$SkipValidation,
    [switch]$KeepLegacyTasks,

    # Only write the rendered task XML to this path (for review or schtasks /XML); registers nothing.
    [string]$OutXml
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

Import-Module ScheduledTasks -ErrorAction Stop

# ----------------------------------------------------------------------------- inputs
if (-not $RepoRoot) { $RepoRoot = Join-Path $PSScriptRoot '..\..' }
$RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path.TrimEnd('\')
if (-not $PythonExe) { $PythonExe = Join-Path $RepoRoot '.venv\Scripts\python.exe' }
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) {
    throw "Python interpreter not found at '$PythonExe'. Run scripts\install.ps1 (creates .venv) or pass -PythonExe."
}
$PythonExe = (Resolve-Path -LiteralPath $PythonExe).Path
if (-not (Test-Path -LiteralPath $PowerShellExe -PathType Leaf)) { throw "PowerShell host not found: $PowerShellExe" }

$runTask = Join-Path $PSScriptRoot 'run-task.ps1'
$template = Join-Path $PSScriptRoot 'TradingSystem-Tick.xml'
foreach ($p in @($runTask, $template)) {
    if (-not (Test-Path -LiteralPath $p -PathType Leaf)) { throw "Missing file: $p" }
}
if ($TaskName -notmatch '^[A-Za-z0-9._-]+$') { throw "Invalid -TaskName '$TaskName'" }
if (-not $TaskFolder.StartsWith('\')) { $TaskFolder = '\' + $TaskFolder }
if (-not $TaskFolder.EndsWith('\')) { $TaskFolder = $TaskFolder + '\' }
if ($TaskFolder -eq '\') { throw 'Use a dedicated task folder (default \TradingSystem\).' }

$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$userId = $identity.Name
$isAdmin = (New-Object System.Security.Principal.WindowsPrincipal($identity)).IsInRole(
    [System.Security.Principal.WindowsBuiltInRole]::Administrator)
if ($LogonType -eq 'S4U' -and -not $isAdmin -and -not $WhatIfPreference) {
    throw 'LogonType S4U requires an elevated (Run as administrator) PowerShell session.'
}

function Format-Arg([string]$Value) {
    if ($Value -match '[\s"]') { return '"' + ($Value -replace '"', '\"') + '"' }
    return $Value
}

# ----------------------------------------------------------------------------- validation
& $PythonExe --version
if ($LASTEXITCODE -ne 0) { throw "'$PythonExe --version' failed with exit code $LASTEXITCODE" }
if ($SkipValidation) {
    Write-Warning 'Skipping `python -m trading_system config validate`.'
}
else {
    Write-Host "Validating configuration (env=$Environment) ..."
    # Child process: exercises the exact task invocation path without leaking env vars into this shell.
    & $PowerShellExe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $runTask -TaskName 'install-validate' `
        -Environment $Environment -RepoRoot $RepoRoot -PythonExe $PythonExe config validate
    if ($LASTEXITCODE -ne 0) {
        throw "Configuration validation failed (exit $LASTEXITCODE). See var\$Environment\logs\task-install-validate.log"
    }
}

# ----------------------------------------------------------------------------- render the task XML
$psArgs = @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden',
    '-File', (Format-Arg $runTask), '-TaskName', $TaskName, '-Environment', $Environment,
    '-RepoRoot', (Format-Arg $RepoRoot), '-PythonExe', (Format-Arg $PythonExe), 'scheduler', '--once') -join ' '
$conhost = Join-Path $env:SystemRoot 'System32\conhost.exe'
$headless = (-not $ShowConsole) -and (Test-Path -LiteralPath $conhost) -and
    ([System.Environment]::OSVersion.Version.Build -ge 19041)
if ($headless) {
    $command = $conhost
    $arguments = "--headless $(Format-Arg $PowerShellExe) $psArgs"
}
else {
    $command = $PowerShellExe
    $arguments = $psArgs
}

[xml]$xml = Get-Content -Raw -LiteralPath $template
$ns = New-Object System.Xml.XmlNamespaceManager($xml.NameTable)
$ns.AddNamespace('t', 'http://schemas.microsoft.com/windows/2004/02/mit/task')
function Set-Node([string]$XPath, [string]$Value) {
    $node = $xml.SelectSingleNode($XPath, $ns)
    if ($null -eq $node) { throw "template node not found: $XPath" }
    $node.InnerText = $Value
}
Set-Node '/t:Task/t:RegistrationInfo/t:URI' "$TaskFolder$TaskName"
Set-Node '/t:Task/t:RegistrationInfo/t:Description' ("Trading system scheduler tick (env=$Environment): every " +
    "$IntervalMinutes min + logon/startup/resume. Runs every due market session and maintenance job; idempotent " +
    "(never double-submits).")
Set-Node '/t:Task/t:Triggers/t:TimeTrigger/t:Repetition/t:Interval' "PT$($IntervalMinutes)M"
Set-Node '/t:Task/t:Triggers/t:TimeTrigger/t:StartBoundary' (Get-Date).Date.ToString('yyyy-MM-ddTHH:mm:ss')
Set-Node '/t:Task/t:Triggers/t:LogonTrigger/t:UserId' $userId
Set-Node '/t:Task/t:Principals/t:Principal/t:UserId' $userId
Set-Node '/t:Task/t:Principals/t:Principal/t:LogonType' $(if ($LogonType -eq 'S4U') { 'S4U' } else { 'InteractiveToken' })
Set-Node '/t:Task/t:Settings/t:WakeToRun' $(if ($WakeToRun) { 'true' } else { 'false' })
Set-Node '/t:Task/t:Actions/t:Exec/t:Command' $command
Set-Node '/t:Task/t:Actions/t:Exec/t:Arguments' $arguments
Set-Node '/t:Task/t:Actions/t:Exec/t:WorkingDirectory' $RepoRoot
if (-not $isAdmin) {
    # Only administrators may register boot triggers; logon + resume triggers cover a laptop.
    $boot = $xml.SelectSingleNode('/t:Task/t:Triggers/t:BootTrigger', $ns)
    [void]$boot.ParentNode.RemoveChild($boot)
    Write-Host 'Not elevated: skipping the at-startup trigger (logon, resume and 15-minute triggers remain).'
}
foreach ($c in @($xml.SelectNodes('//comment()'))) { [void]$c.ParentNode.RemoveChild($c) }
$xmlText = $xml.OuterXml
if ($OutXml) {
    if (-not [System.IO.Path]::IsPathRooted($OutXml)) { $OutXml = Join-Path (Get-Location).Path $OutXml }
    $writerSettings = New-Object System.Xml.XmlWriterSettings
    $writerSettings.Indent = $true
    $writerSettings.Encoding = [System.Text.Encoding]::Unicode  # schtasks /XML expects UTF-16
    $writer = [System.Xml.XmlWriter]::Create($OutXml, $writerSettings)
    try { $xml.Save($writer) } finally { $writer.Dispose() }
    Write-Host "Rendered task XML written to $OutXml (nothing registered)"
    return
}

# ----------------------------------------------------------------------------- register
$fullName = "$TaskFolder$TaskName"
if (-not $KeepLegacyTasks) {
    foreach ($legacy in @('TradingSystem-IN-Daily', 'TradingSystem-US-Daily', 'TradingSystem-Backup', 'TradingSystem-Health')) {
        $old = Get-ScheduledTask -TaskPath $TaskFolder -TaskName $legacy -ErrorAction SilentlyContinue
        if ($old -and $PSCmdlet.ShouldProcess("$TaskFolder$legacy", 'Unregister legacy per-market task')) {
            Unregister-ScheduledTask -TaskPath $TaskFolder -TaskName $legacy -Confirm:$false
            Write-Host "Removed legacy task $TaskFolder$legacy"
        }
    }
}
if ($PSCmdlet.ShouldProcess($fullName, "Register scheduled task as $userId ($LogonType)")) {
    Register-ScheduledTask -TaskPath $TaskFolder -TaskName $TaskName -Xml $xmlText -Force | Out-Null
    Write-Host "Registered $fullName (every $IntervalMinutes min, logon, resume$(if ($isAdmin) { ', startup' }))"
    $info = Get-ScheduledTask -TaskPath $TaskFolder -TaskName $TaskName | Get-ScheduledTaskInfo
    Write-Host "Next run: $($info.NextRunTime)"
    Write-Host "Logs: $(Join-Path $RepoRoot "var\$Environment\logs")\task-$TaskName.log"
    Write-Host "Run a tick now: Start-ScheduledTask -TaskPath '$TaskFolder' -TaskName '$TaskName'"
}
else {
    Write-Host "[WhatIf] $fullName"
    Write-Host "         $command $arguments"
}
