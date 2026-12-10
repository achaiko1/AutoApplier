# Operations

## Rollout

1. **Dry runs.** Default mode. The agent fills real forms and stops before submitting. Review
   Applications and Exceptions in the dashboard; answer exception questions once and the answer is
   saved for every later form that asks the same thing.
2. **Live pilot.** Enable live mode (dashboard button, phrase `SUBMIT REAL APPLICATIONS`, or
   `python -m job_agent live on`) with `daily_limit: 5`. Check each confirmation in the Sheet.
3. **Scale.** Raise `daily_limit` to 100 once confirmations are verified.

Safety rails that stay on in live mode:

- A durable "submit clicked" marker is written before every submit. After a crash those attempts
  become *Submission uncertain* and are never retried automatically.
- Duplicate detection across sources and against everything already submitted.
- At most `rate_limits.per_company_daily` applications per company per day, spacing per ATS host.
- CAPTCHA, bot check or login wall: the job is marked Blocked; nothing is bypassed.
- `data/KILL` stops all applying at the start of the next job.

## Running continuously

The scheduler runs inside `serve`. Keep it alive with your OS service manager.

**macOS (launchd)**, `~/Library/LaunchAgents/com.jobagent.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.jobagent</string>
  <key>ProgramArguments</key><array>
    <string>/PATH/TO/auto-applier/.venv/bin/python</string><string>-m</string><string>job_agent</string><string>serve</string>
  </array>
  <key>WorkingDirectory</key><string>/PATH/TO/auto-applier</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardErrorPath</key><string>/PATH/TO/auto-applier/data/logs/launchd.err</string>
</dict></plist>
```

`launchctl load ~/Library/LaunchAgents/com.jobagent.plist`. Also stop the Mac from sleeping
while plugged in (System Settings > Battery > Options), or the agent pauses with it.

**Linux (systemd --user)**, `~/.config/systemd/user/job-agent.service`:

```ini
[Unit]
Description=Job agent
[Service]
WorkingDirectory=/PATH/TO/auto-applier
ExecStart=/PATH/TO/auto-applier/.venv/bin/python -m job_agent serve
Restart=always
[Install]
WantedBy=default.target
```

`systemctl --user enable --now job-agent && loginctl enable-linger $USER`

<a id="windows"></a>**Windows**: `scripts\install-windows.ps1` does all of this. It registers a scheduled task
named **JobAgent** that runs `.venv\Scripts\pythonw.exe -m job_agent serve` (no console window) at
log-on, keeps running on battery, and restarts every minute if it stops. `-KeepAwake` sets
"sleep when plugged in" to never (undo: `powercfg /change standby-timeout-ac 30`).

```powershell
Get-ScheduledTask JobAgent | Get-ScheduledTaskInfo   # status / last run
Stop-ScheduledTask JobAgent; Start-ScheduledTask JobAgent
Get-Content data\logs\job_agent.log -Tail 50 -Wait  # live log
Unregister-ScheduledTask JobAgent                     # remove autostart
```

Claude Code on Windows: install with `irm https://claude.ai/install.ps1 | iex`, run `claude` once
and sign in. The agent finds `claude.exe` (native install) or an npm install automatically and
runs it without a console window.

## Credentials

All secrets live in `.env` and `secrets/`, both git-ignored, and are never written to logs, the
Sheet or application records.

- **Claude subscription (default AI)**: install Claude Code, run `claude` once and sign in with
  your Claude account. Then `python -m job_agent ai-test`. Usage is shared with your own chats.
- **Anthropic API (optional)**: `ANTHROPIC_API_KEY`, set `llm.backend: api`. Caps:
  `api_budget.anthropic_daily_usd` (default $1) and `anthropic_monthly_usd` (default $15).
- **SerpApi**: `SERPAPI_API_KEY`. Daily search cap `api_budget.serpapi_daily_searches`.
- **Job-alert email**: create LinkedIn / Indeed / Glassdoor alerts that go to a Gmail inbox; set
  `ALERTS_IMAP_USER` and an app password in `ALERTS_IMAP_PASSWORD` (Google Account > Security >
  App passwords). The mailbox is opened read-only.
- **Google Sheets + Drive** (your own Google account, about 5 minutes once):
  1. Create a Google Cloud project: https://console.cloud.google.com/projectcreate
  2. Enable the Sheets API and the Drive API:
     https://console.cloud.google.com/apis/library/sheets.googleapis.com and
     https://console.cloud.google.com/apis/library/drive.googleapis.com
  3. Google Auth Platform > Get started (https://console.cloud.google.com/auth/overview): app name
     "Job Agent", your email, audience **External**. Then Audience > **Publish app** (otherwise the
     sign-in expires every 7 days; Google shows an "unverified app" warning for your own app, which is
     expected: click Advanced > Go to Job Agent).
  4. Clients > Create client > **Desktop app** (https://console.cloud.google.com/auth/clients), download
     the JSON, save it as `secrets/google_oauth_client.json`.
  5. `python -m job_agent google-login`: signs you in, creates the "SWE Application Tracker" sheet with
     every tab and a Drive folder for submitted resume PDFs, and writes the ids to `.env`. The app can
     only see files it created (drive.file scope).
  Without Google, the tracker is written to `data/exports/*.csv`.

## Data

`JOB_AGENT_DATA_DIR` (default `./data`) holds settings, your profile, resumes, tailored resume
versions (`resumes/tailored/`, never overwriting the original), screenshots and the SQLite database.
Back it up; never commit it.
