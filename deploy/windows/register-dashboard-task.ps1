<#
.SYNOPSIS
    OPTIONAL: keep the read-only dashboard running (\TradingSystem\Dashboard): logon, resume, watchdog.

.DESCRIPTION
    Registers a per-user Task Scheduler task that runs
        open-dashboard.ps1 -Background -NoBrowser
    at logon (+30 s), on resume from sleep (+1 min; System log, Microsoft-Windows-Power-Troubleshooter
    EventID 1) and every -WatchdogMinutes (default 5) as a watchdog, so http://127.0.0.1:8787/ comes back
    by itself after sleep, a crash or a hang. open-dashboard.ps1 is idempotent: if /healthz answers it
    does nothing; if the port is held by a hung dashboard of this system it restarts it; it never stops
    any other process. The action runs under `conhost.exe --headless` so no console window flashes.

    Nothing is registered unless you run this script yourself. The dashboard is read-only and bound to
    127.0.0.1. -Unregister removes the task. -WhatIf shows what would happen.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File deploy\windows\register-dashboard-task.ps1
.EXAMPLE
    deploy\windows\register-dashboard-task.ps1 -Unregister
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [ValidateRange(1024, 65535)]
    [int]$Port = 8787,

    [ValidateSet('backtest', 'paper', 'sandbox', 'live')]
    [string]$Environment = 'paper',

    [string]$TaskPath = '\TradingSystem\',

    [string]$TaskName = 'Dashboard',

    # Watchdog interval: how often the task re-checks /healthz and restarts a dead/hung dashboard.
    [ValidateRange(1, 60)]
    [int]$WatchdogMinutes = 5,

    [switch]$ShowConsole,

    [switch]$Unregister
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if ($Unregister) {
    if (Get-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName -ErrorAction SilentlyContinue) {
        if ($PSCmdlet.ShouldProcess("$TaskPath$TaskName", 'Unregister scheduled task')) {
            Unregister-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName -Confirm:$false
            Write-Host "Removed $TaskPath$TaskName"
        }
    }
    else { Write-Host "$TaskPath$TaskName is not registered" }
    exit 0
}

function ConvertTo-XmlText([string]$Value) { return [System.Security.SecurityElement]::Escape($Value) }

$script = Join-Path $PSScriptRoot 'open-dashboard.ps1'
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path.TrimEnd('\')
$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$psArgs = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`" -Background " +
          "-NoBrowser -Port $Port -Environment $Environment"
$conhost = Join-Path $env:SystemRoot 'System32\conhost.exe'
if ((-not $ShowConsole) -and (Test-Path -LiteralPath $conhost) -and
        ([System.Environment]::OSVersion.Version.Build -ge 19041)) {
    $command = $conhost
    $arguments = "--headless `"$powershell`" $psArgs"
}
else {
    $command = $powershell
    $arguments = $psArgs
}
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$resumeQuery = "<QueryList><Query Id=`"0`" Path=`"System`"><Select Path=`"System`">*[System[Provider[@Name=" +
               "'Microsoft-Windows-Power-Troubleshooter'] and EventID=1]]</Select></Query></QueryList>"
$start = (Get-Date).Date.ToString('yyyy-MM-ddTHH:mm:ss')

$xmlText = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <URI>$(ConvertTo-XmlText "$TaskPath$TaskName")</URI>
    <Description>Read-only trading dashboard on http://127.0.0.1:$Port (env=$Environment; never trades). Logon, resume from sleep and a $WatchdogMinutes-minute watchdog that restarts it when /healthz fails.</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>$(ConvertTo-XmlText $user)</UserId>
      <Delay>PT30S</Delay>
    </LogonTrigger>
    <EventTrigger>
      <Enabled>true</Enabled>
      <Subscription>$(ConvertTo-XmlText $resumeQuery)</Subscription>
      <Delay>PT1M</Delay>
    </EventTrigger>
    <TimeTrigger>
      <Repetition>
        <Interval>PT$($WatchdogMinutes)M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>$start</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>$(ConvertTo-XmlText $user)</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$(ConvertTo-XmlText $command)</Command>
      <Arguments>$(ConvertTo-XmlText $arguments)</Arguments>
      <WorkingDirectory>$(ConvertTo-XmlText $repoRoot)</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@
[void]([xml]$xmlText)  # fail fast on malformed XML

if ($PSCmdlet.ShouldProcess("$TaskPath$TaskName", "Register dashboard task: $command $arguments")) {
    Register-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName -Xml $xmlText -Force | Out-Null
    Write-Host ("Registered $TaskPath$TaskName (logon, resume from sleep, watchdog every $WatchdogMinutes min). " +
                'Remove with: register-dashboard-task.ps1 -Unregister')
}
