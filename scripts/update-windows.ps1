# Job Agent self-update (run by the "JobAgentUpdate" scheduled task, or by hand).
#
#   1. fetch main; stop here if nothing changed
#   2. wait until no application is being filled in right now
#   3. pull, reinstall dependencies if pyproject.toml changed, run the test suite
#   4. restart the agent and check the dashboard answers
#   5. any failure: go back to the previous version and restart that, and remember the failed version
#      (data\update.bad) so it is not retried every hour; the on-call agent reverts it if it was its own fix
#
# Never touches data\, .env or secrets\ (they are not in git). Log: data\logs\update.log
param([int]$Port = 8000, [switch]$Force)

$ErrorActionPreference = "Continue"  # native git/pip write progress to stderr
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $Root
$VPy = Join-Path $Root ".venv\Scripts\python.exe"
$LogDir = Join-Path $Root "data\logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$Log = Join-Path $LogDir "update.log"
function Say($m) { $line = "{0} {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $m; Add-Content -Path $Log -Value $line -Encoding UTF8; Write-Host $line }
function RunGit { & git.exe @args 2>&1 | Out-String }

# one update at a time
$Lock = Join-Path $LogDir "update.lock"
if (Test-Path $Lock) {
  $lockPid = 0; [int]::TryParse(((Get-Content $Lock -ErrorAction SilentlyContinue) | Select-Object -First 1), [ref]$lockPid) | Out-Null
  $alive = $lockPid -and (Get-Process -Id $lockPid -ErrorAction SilentlyContinue)
  $fresh = (Get-Item $Lock).LastWriteTime -gt (Get-Date).AddMinutes(-20)
  if ($alive -and $fresh) { Say "another update is running (process $lockPid); it finishes within about 10 minutes"; exit 0 }
  Say "removing a stale update lock"
  Remove-Item -Path $Lock -ErrorAction SilentlyContinue
}
Set-Content -Path $Lock -Value $PID

function HiddenAction($ps1) {
  # wscript + run-hidden.vbs: no console window flashes up when the task runs
  $vbs = Join-Path $Root "scripts\run-hidden.vbs"
  New-ScheduledTaskAction -Execute "wscript.exe" -Argument "`"$vbs`" `"$ps1`" -Port $Port" -WorkingDirectory $Root
}

try {
  # tasks registered before 2026-12-13 start powershell.exe directly, which flashes a window: switch them
  foreach ($t in @(@("JobAgentUpdate", "scripts\update-windows.ps1"), @("JobAgentKeepAlive", "scripts\keepalive-windows.ps1"))) {
    $task = Get-ScheduledTask -TaskName $t[0] -ErrorAction SilentlyContinue
    if ($task -and ($task.Actions | Select-Object -First 1).Execute -notmatch "wscript") {
      try {
        Set-ScheduledTask -TaskName $t[0] -Action (HiddenAction (Join-Path $Root $t[1])) -ErrorAction Stop | Out-Null
        Say "task $($t[0]) now runs without a window"
      } catch { Say "could not switch $($t[0]) to run hidden: $($_.Exception.Message)" }
    }
  }
  # older installs have no keep-alive task yet: add it (restarts the agent if it exits or freezes)
  if (-not (Get-ScheduledTask -TaskName "JobAgentKeepAlive" -ErrorAction SilentlyContinue)) {
    $ka = Join-Path $Root "scripts\keepalive-windows.ps1"
    $kaAction = HiddenAction $ka
    $kaTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
    $kaSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
      -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew
    $kaPrincipal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
    try {
      Register-ScheduledTask -TaskName "JobAgentKeepAlive" -Action $kaAction -Trigger $kaTrigger -Settings $kaSettings `
        -Principal $kaPrincipal -Description "Job Agent: restarts the agent if it exited or froze" -Force -ErrorAction Stop | Out-Null
      Say "added the keep-alive task (checks the agent every 5 minutes)"
    } catch { Say "could not add the keep-alive task: $($_.Exception.Message)" }
  }

  RunGit fetch --quiet origin main | Out-Null
  if ($LASTEXITCODE -ne 0) { Say "git fetch failed (offline or sign-in needed)"; exit 1 }
  $old = (RunGit rev-parse HEAD).Trim()
  $new = (RunGit rev-parse origin/main).Trim()
  if ($old -eq $new -and -not $Force) { exit 0 }
  $BadFile = Join-Path $Root "data\update.bad"
  if ((Test-Path $BadFile) -and ((Get-Content $BadFile -ErrorAction SilentlyContinue | Select-Object -First 1) -eq $new) -and -not $Force) {
    exit 0  # this exact version failed to install before (logged then): wait for a newer one
  }
  $agentTask = Get-ScheduledTask -TaskName "JobAgent" -ErrorAction SilentlyContinue
  $agentOff = (Test-Path (Join-Path $Root "data\KILL")) -or -not $agentTask -or $agentTask.State -eq "Disabled"
  if ((RunGit status --porcelain --untracked-files=no).Trim()) {
    Say "local code changes found; not updating automatically (run: git status)"; exit 1
  }

  # ask the agent to start no new applications, then wait (up to 8 min) for the ones in progress to finish
  $Drain = Join-Path $Root "data\update.drain"
  Set-Content -Path $Drain -Value (Get-Date -Format o)
  Say "waiting for browsers to finish their current applications (up to 8 minutes)"
  for ($i = 0; $i -lt 16; $i++) {  # at most 8 minutes: then restart anyway (unfinished tries are retried)
    & $VPy -m job_agent idle | Out-Null
    if ($LASTEXITCODE -eq 0) { break }
    Write-Host ("  still applying, waited {0} s" -f (($i + 1) * 30))
    Start-Sleep -Seconds 30
  }

  $depsChanged = [bool]((RunGit diff --name-only $old $new -- pyproject.toml).Trim())
  Say "updating $($old.Substring(0,7)) -> $($new.Substring(0,7))"
  RunGit merge --ff-only --quiet $new | Out-Null
  if ($LASTEXITCODE -ne 0) {
    # main's history was rewritten upstream (same code, new commit ids). There are no local code changes
    # (checked above), so take the published version as is.
    Say "history was rewritten upstream: switching to the published version"
    RunGit reset --hard --quiet $new | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "could not switch to the published version" }
  }

  if ($depsChanged) {
    Say "dependencies changed: installing"
    & $VPy -m pip install --quiet --disable-pip-version-check -e ".[dev]" 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
  }
  & $VPy -m pip show pytest 2>&1 | Out-Null
  if ($LASTEXITCODE -ne 0) { & $VPy -m pip install --quiet --disable-pip-version-check pytest 2>&1 | Out-Null }

  Say "running checks before restarting"
  $tests = & $VPy -m pytest -q -x --no-header -p no:cacheprovider 2>&1 | Out-String
  if ($LASTEXITCODE -ne 0) { Say ($tests.Trim().Split("`n") | Select-Object -Last 3 | Out-String); throw "tests failed" }

  Remove-Item -Path $Drain -ErrorAction SilentlyContinue
  if ($agentOff) { Say "updated to $($new.Substring(0,7)); the agent is turned off, so it was left off"; exit 0 }
  Stop-ScheduledTask -TaskName "JobAgent" -ErrorAction SilentlyContinue
  Start-Sleep -Seconds 3
  Start-ScheduledTask -TaskName "JobAgent"
  $ok = $false
  for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Seconds 3
    try { Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/status" -TimeoutSec 5 | Out-Null; $ok = $true; break } catch {}
  }
  if (-not $ok) { throw "the agent did not start" }
  # still up a minute later? (catches a version that starts and then crashes right away)
  Start-Sleep -Seconds 60
  $ok = $false
  for ($i = 0; $i -lt 5; $i++) {
    try { Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/status" -TimeoutSec 10 | Out-Null; $ok = $true; break } catch { Start-Sleep -Seconds 5 }
  }
  if (-not $ok) { throw "the agent stopped answering a minute after the restart" }
  Remove-Item -Path (Join-Path $Root "data\update.bad") -ErrorAction SilentlyContinue
  Say "updated to $($new.Substring(0,7)); agent restarted"
}
catch {
  Say "update failed: $($_.Exception.Message). Going back to $($old.Substring(0,7))"
  if ($new -and $new -ne $old) { Set-Content -Path (Join-Path $Root "data\update.bad") -Value $new -Encoding ASCII }
  if ($Drain) { Remove-Item -Path $Drain -ErrorAction SilentlyContinue }
  if ($old) {
    RunGit reset --hard --quiet $old | Out-Null
    if ($depsChanged) { & $VPy -m pip install --quiet --disable-pip-version-check -e . 2>&1 | Out-Null }
    if (-not $agentOff) {
      Stop-ScheduledTask -TaskName "JobAgent" -ErrorAction SilentlyContinue
      Start-Sleep -Seconds 3
      Start-ScheduledTask -TaskName "JobAgent"
    }
    Say "rolled back to $($old.Substring(0,7))"
  }
  exit 1
}
finally {
  if ($Drain) { Remove-Item -Path $Drain -ErrorAction SilentlyContinue }
  Remove-Item -Path $Lock -ErrorAction SilentlyContinue
}
