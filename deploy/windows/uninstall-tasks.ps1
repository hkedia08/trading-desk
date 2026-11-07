<#
.SYNOPSIS
    Removes all trading-system Scheduled Tasks from -TaskFolder (default \TradingSystem\): the Tick task
    and any legacy per-market tasks from older versions, then deletes the folder if it is empty.
    State, logs and backups are not touched; nothing runs automatically afterwards.

.EXAMPLE
    .\uninstall-tasks.ps1 -WhatIf
#>
[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = 'Medium')]
param(
    [string]$TaskFolder = '\TradingSystem\'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

Import-Module ScheduledTasks -ErrorAction Stop

if (-not $TaskFolder.StartsWith('\')) { $TaskFolder = '\' + $TaskFolder }
if (-not $TaskFolder.EndsWith('\')) { $TaskFolder = $TaskFolder + '\' }
if ($TaskFolder -eq '\') { throw 'Refusing to operate on the root task folder; pass the dedicated folder.' }

$tasks = @(Get-ScheduledTask -TaskPath $TaskFolder -ErrorAction SilentlyContinue)
if ($tasks.Count -eq 0) {
    Write-Host "No tasks found in $TaskFolder"
}
foreach ($t in $tasks) {
    $fullName = "$($t.TaskPath)$($t.TaskName)"
    if ($PSCmdlet.ShouldProcess($fullName, 'Unregister scheduled task')) {
        if ($t.State -eq 'Running') { Stop-ScheduledTask -TaskPath $t.TaskPath -TaskName $t.TaskName }
        Unregister-ScheduledTask -TaskPath $t.TaskPath -TaskName $t.TaskName -Confirm:$false
        Write-Host "Removed $fullName"
    }
}

$folderName = $TaskFolder.Trim('\')
if ($PSCmdlet.ShouldProcess($TaskFolder, 'Delete task folder if empty')) {
    try {
        $service = New-Object -ComObject 'Schedule.Service'
        $service.Connect()
        $folder = $service.GetFolder($TaskFolder.TrimEnd('\'))
        if ($folder.GetTasks(1).Count -eq 0 -and $folder.GetFolders(0).Count -eq 0) {
            $parentPath = Split-Path -Path $TaskFolder.TrimEnd('\') -Parent
            if (-not $parentPath) { $parentPath = '\' }
            $service.GetFolder($parentPath).DeleteFolder((Split-Path -Path $folderName -Leaf), 0)
            Write-Host "Deleted folder $TaskFolder"
        }
    }
    catch {
        Write-Verbose "Task folder $TaskFolder not removed: $($_.Exception.Message)"
    }
}
