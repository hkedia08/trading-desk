<#
.SYNOPSIS
    OPTIONAL: start the read-only dashboard automatically at logon (\TradingSystem\Dashboard).

.DESCRIPTION
    Registers a per-user Task Scheduler task that runs
        open-dashboard.ps1 -Background -NoBrowser
    when you log on, so http://127.0.0.1:8787/ is always available. Nothing is registered unless you run
    this script yourself. The dashboard is read-only and bound to 127.0.0.1.

    -Unregister removes the task. -WhatIf shows what would happen.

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

$script = Join-Path $PSScriptRoot 'open-dashboard.ps1'
$argLine = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`" -Background -NoBrowser " +
           "-Port $Port -Environment $Environment"
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $argLine -WorkingDirectory (Join-Path $PSScriptRoot '..\..')
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

if ($PSCmdlet.ShouldProcess("$TaskPath$TaskName", "Register logon task: powershell.exe $argLine")) {
    Register-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName -Action $action -Trigger $trigger `
        -Settings $settings -Principal $principal `
        -Description 'Read-only trading dashboard on http://127.0.0.1 (never trades).' -Force | Out-Null
    Write-Host "Registered $TaskPath$TaskName (at logon). Remove with: register-dashboard-task.ps1 -Unregister"
}
