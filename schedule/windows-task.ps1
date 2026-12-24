# Windows. Every day at 06:00 in the computer's own time zone, or as soon as it is on again. You have to be logged on.
# Install: open PowerShell in the project folder and run
#   powershell -ExecutionPolicy Bypass -File schedule\windows-task.ps1
# Remove:
#   Unregister-ScheduledTask -TaskName "Bellhaven CRM sync"
# This only adds proposals for review; it never writes to the CRM.
$ErrorActionPreference = "Stop"

$project = Split-Path -Parent $PSScriptRoot
$uv = (Get-Command uv).Source
$command = "/c `"`"$uv`" run --locked python -m bellhaven.run >> run.log 2>&1`""

$action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument $command -WorkingDirectory $project
$trigger = New-ScheduledTaskTrigger -Daily -At "06:00"
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 1)

Register-ScheduledTask -TaskName "Bellhaven CRM sync" -Action $action -Trigger $trigger -Settings $settings `
    -Description "Compares Bellhaven's website with the CRM and queues what differs." -Force
