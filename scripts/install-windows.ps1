<#
  Job Agent: one-step install for Windows 10/11.

  Run from the AutoApplier folder in PowerShell:
      powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1

  What it does:
    1. checks Python 3.11+ (installs it with winget if missing and you agree)
    2. creates .venv, installs the app and a Chromium browser for Playwright
    3. creates data\ and .env (if missing); imports a data bundle zip if you pass -DataBundle
    4. registers a "JobAgent" scheduled task that starts the agent at log-on, in the background,
       restarts it if it stops, and keeps running on battery
    5. optionally (-KeepAwake) stops the PC from sleeping while plugged in
    6. starts the agent and opens the dashboard
  Nothing here needs administrator rights except -KeepAwake.
#>
param(
  [string]$DataBundle = "",
  [switch]$KeepAwake,
  [switch]$NoTask,
  [switch]$NoAutoUpdate,
  [int]$Port = 8000
)
$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $Root
Write-Host "Installing Job Agent in $Root" -ForegroundColor Cyan

# ---------------------------------------------------------------- 1. Python
function Find-Python {
  foreach ($c in @("py -3.13", "py -3.12", "py -3.11", "python")) {
    try {
      $parts = $c -split " "; $exe = $parts[0]; $rest = @($parts | Select-Object -Skip 1)
      $v = & $exe @rest -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
      if ($LASTEXITCODE -eq 0 -and $v -and [version]$v -ge [version]"3.11") { return $c }
    } catch {}
  }
  return $null
}
$py = Find-Python
if (-not $py) {
  $ans = Read-Host "Python 3.11+ not found. Install Python 3.13 with winget now? (y/n)"
  if ($ans -ne "y") { throw "Install Python 3.11+ from https://www.python.org/downloads/ and run this again." }
  winget install -e --id Python.Python.3.13 --accept-source-agreements --accept-package-agreements
  $env:Path = [Environment]::GetEnvironmentVariable("Path", "User") + ";" + [Environment]::GetEnvironmentVariable("Path", "Machine")
  $py = Find-Python
  if (-not $py) { throw "Python was installed but is not on PATH yet. Open a new PowerShell window and run this again." }
}
Write-Host "Using $py"

# ---------------------------------------------------------------- 2. venv + packages
if (-not (Test-Path ".venv\Scripts\python.exe")) {
  $parts = $py -split " "; $exe = $parts[0]; $rest = @($parts | Select-Object -Skip 1)
  & $exe @rest -m venv .venv
}
$VPy = Join-Path $Root ".venv\Scripts\python.exe"
$VPyw = Join-Path $Root ".venv\Scripts\pythonw.exe"
& $VPy -m pip install --upgrade pip --quiet
& $VPy -m pip install -e . --quiet
& $VPy -m playwright install chromium

# ---------------------------------------------------------------- 3. data + .env
if (-not (Test-Path ".env")) { Copy-Item ".env.example" ".env"; Write-Host "Created .env (add keys later; all optional)" }
if ($DataBundle) {
  if (-not (Test-Path $DataBundle)) { throw "Data bundle not found: $DataBundle" }
  Expand-Archive -Path $DataBundle -DestinationPath $Root -Force
  Write-Host "Imported your profile, settings and resume from $DataBundle"
}
$env:JOB_AGENT_DATA_DIR = Join-Path $Root "data"
& $VPy -c "from job_agent.config import ConfigStore; ConfigStore(); print('data folder ready')"

# Claude Code (uses your Claude subscription for AI writing; optional)
$claude = Get-Command claude -ErrorAction SilentlyContinue
if (-not $claude -and -not (Test-Path "$env:USERPROFILE\.local\bin\claude.exe")) {
  Write-Host ""
  Write-Host "Claude Code is not installed. For AI writing on your Claude plan, run:" -ForegroundColor Yellow
  Write-Host "    irm https://claude.ai/install.ps1 | iex" -ForegroundColor Yellow
  Write-Host "then run 'claude' once and sign in with your Claude account. The agent works without it." -ForegroundColor Yellow
}

# ---------------------------------------------------------------- 4. start at log-on
if (-not $NoTask) {
  $action = New-ScheduledTaskAction -Execute $VPyw -Argument "-m job_agent serve --port $Port" -WorkingDirectory $Root
  $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
  $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
  $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
  Register-ScheduledTask -TaskName "JobAgent" -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
    -Description "Job Agent: finds and applies to jobs in the background" -Force | Out-Null
  Write-Host "Registered scheduled task 'JobAgent' (starts at log-on, restarts if it stops)."
}

# ---------------------------------------------------------------- 4b. automatic updates
if (-not $NoTask -and -not $NoAutoUpdate) {
  & (Join-Path $PSScriptRoot "install-updater.ps1") -Port $Port
}

# ---------------------------------------------------------------- 5. keep awake (optional)
if ($KeepAwake) {
  powercfg /change standby-timeout-ac 0
  Write-Host "Sleep disabled while plugged in (undo: powercfg /change standby-timeout-ac 30)."
} else {
  Write-Host "Tip: the agent pauses when the PC sleeps. Re-run with -KeepAwake to stop sleep while plugged in."
}

# ---------------------------------------------------------------- 6. start + open dashboard
if (-not $NoTask) { Start-ScheduledTask -TaskName "JobAgent" } else { Start-Process $VPyw -ArgumentList "-m job_agent serve --port $Port" -WorkingDirectory $Root }
Start-Sleep -Seconds 6
Start-Process "http://127.0.0.1:$Port"
Write-Host ""
Write-Host "Done. Dashboard: http://127.0.0.1:$Port   Logs: data\logs\job_agent.log" -ForegroundColor Green
Write-Host "Stop:    Stop-ScheduledTask JobAgent      Remove: Unregister-ScheduledTask JobAgent"
