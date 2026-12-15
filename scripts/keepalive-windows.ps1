# Job Agent keep-alive (run every 5 minutes by the "JobAgentKeepAlive" scheduled task).
#
# The agent's own watchdog fixes stalls inside the app, but it cannot help if the app itself has
# exited or frozen. This script checks from outside and restarts it:
#   - the dashboard does not answer             -> start the "JobAgent" task again
#   - the agent is set to run but has reported nothing for 45+ minutes -> restart it
#   - an update pause was left behind by an update that died            -> remove it
# It never starts applying if you paused or stopped the agent yourself. Log: data\logs\keepalive.log
param([int]$Port = 8000)

$ErrorActionPreference = "Continue"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $Root
$VPy = Join-Path $Root ".venv\Scripts\python.exe"
$LogDir = Join-Path $Root "data\logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Log = Join-Path $LogDir "keepalive.log"
function Say($m) { $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $m; Add-Content -Path $Log -Value $line -Encoding UTF8; Write-Host $line }

# keep the log small
if ((Test-Path $Log) -and (Get-Item $Log).Length -gt 1MB) { Get-Content $Log -Tail 500 | Set-Content $Log -Encoding UTF8 }

# heartbeat + task states, so diagnose (and remote checks) can see the scheduled tasks are alive
try {
  $states = @{ at = (Get-Date).ToUniversalTime().ToString("o") }
  foreach ($n in @("JobAgent", "JobAgentUpdate", "JobAgentKeepAlive")) {
    $t = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
    $states[$n] = if ($t) { "$($t.State)" } else { "missing" }
  }
  $states | ConvertTo-Json -Compress | Set-Content -Path (Join-Path $LogDir "tasks.json") -Encoding UTF8
} catch { }

# you turned the agent off (KILL file, or the JobAgent task disabled): leave it off
if (Test-Path (Join-Path $Root "data\KILL")) { exit 0 }
$task = Get-ScheduledTask -TaskName "JobAgent" -ErrorAction SilentlyContinue
if (-not $task -or $task.State -eq "Disabled") { exit 0 }

# the agent is meant to run: the hourly updater must be on too (a pause can leave it disabled)
$upd = Get-ScheduledTask -TaskName "JobAgentUpdate" -ErrorAction SilentlyContinue
if ($upd -and $upd.State -eq "Disabled") {
  try { Enable-ScheduledTask -TaskName "JobAgentUpdate" -ErrorAction Stop | Out-Null; Say "turned the hourly updater back on" }
  catch { Say "could not turn the hourly updater back on: $($_.Exception.Message)" }
}

# an update is running right now: it restarts the agent itself
$Lock = Join-Path $LogDir "update.lock"
if (Test-Path $Lock) {
  $lockPid = 0; [int]::TryParse(((Get-Content $Lock -ErrorAction SilentlyContinue) | Select-Object -First 1), [ref]$lockPid) | Out-Null
  if ($lockPid -and (Get-Process -Id $lockPid -ErrorAction SilentlyContinue) -and (Get-Item $Lock).LastWriteTime -gt (Get-Date).AddMinutes(-20)) { exit 0 }
  Remove-Item -Path $Lock -ErrorAction SilentlyContinue
  Say "removed a stale update lock"
}
$Drain = Join-Path $Root "data\update.drain"
if ((Test-Path $Drain) -and (Get-Item $Drain).LastWriteTime -lt (Get-Date).AddMinutes(-20)) {
  Remove-Item -Path $Drain -ErrorAction SilentlyContinue
  Say "removed an update pause left behind for 20+ minutes"
}

function Answers {
  for ($i = 0; $i -lt 3; $i++) {
    try { Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/status" -TimeoutSec 20 | Out-Null; return $true } catch { Start-Sleep -Seconds 10 }
  }
  return $false
}

function Restart-Agent($why) {
  Say "restarting the agent: $why"
  Stop-ScheduledTask -TaskName "JobAgent" -ErrorAction SilentlyContinue
  Start-Sleep -Seconds 3
  # a frozen process can outlive the task: end any agent left running from this folder
  Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*job_agent serve*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  Start-Sleep -Seconds 2
  Start-ScheduledTask -TaskName "JobAgent"
  for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Seconds 3
    try { Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/status" -TimeoutSec 5 | Out-Null; Say "agent is back up"; return } catch {}
  }
  Say "the agent did not answer after the restart; will try again in 5 minutes"
}

if (-not (Answers)) { Restart-Agent "the dashboard did not answer"; exit 0 }

$out = (& $VPy -m job_agent health 2>&1 | Out-String).Trim()
if ($LASTEXITCODE -eq 3) { Restart-Agent $out }
