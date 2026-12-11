# Registers the "JobAgentUpdate" scheduled task: every hour, scripts\update-windows.ps1 pulls
# the latest version, tests it, restarts the agent, and rolls back if anything fails.
# Run once:  powershell -ExecutionPolicy Bypass -File scripts\install-updater.ps1
param([int]$Port = 8000, [int]$EveryMinutes = 60)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Script = Join-Path $Root "scripts\update-windows.ps1"
$VPy = Join-Path $Root ".venv\Scripts\python.exe"

# the updater runs the test suite before switching versions
& $VPy -m pip install --quiet --disable-pip-version-check pytest | Out-Null

$arg = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Script`" -Port $Port"
$action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $arg -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Minutes $EveryMinutes)
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
  -ExecutionTimeLimit (New-TimeSpan -Hours 1) -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "JobAgentUpdate" -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
  -Description "Job Agent: installs new versions automatically (tested first, rolled back on failure)" -Force | Out-Null

# keep-alive: every 5 minutes, restart the agent if it exited or froze
$ka = Join-Path $Root "scripts\keepalive-windows.ps1"
$kaArg = "-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$ka`" -Port $Port"
$kaAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $kaArg -WorkingDirectory $Root
$kaTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$kaSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
  -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "JobAgentKeepAlive" -Action $kaAction -Trigger $kaTrigger -Settings $kaSettings -Principal $principal `
  -Description "Job Agent: restarts the agent if it exited or froze" -Force | Out-Null
Write-Host "Keep-alive is on: checks every 5 minutes. Log: data\logs\keepalive.log" -ForegroundColor Green

Write-Host "Automatic updates are on: every $EveryMinutes minutes. Log: data\logs\update.log" -ForegroundColor Green
Write-Host "Turn off:  Unregister-ScheduledTask -TaskName JobAgentUpdate -Confirm:`$false"
