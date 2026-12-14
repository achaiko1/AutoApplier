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
- CAPTCHA, bot check or login wall: nothing is bypassed, solved or disguised. A job a bot check stopped
  goes to a back queue, and the agent looks for the same posting on another of the employer's own forms
  (see "Other forms for the same job" below).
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
- **ChatGPT plan as backup (optional)**: when Claude's plan limit is hit, the agent continues with
  OpenAI's Codex CLI signed in with your ChatGPT plan (`llm.fallback: codex`, the default). Install it
  with `npm install -g @openai/codex`, run `codex login` and choose "Sign in with ChatGPT", then
  `python -m job_agent ai-test`. Applications pause only when both plans are out of usage.
- **Anthropic API (optional)**: `ANTHROPIC_API_KEY`, set `llm.backend: api`. Caps:
  `api_budget.anthropic_daily_usd` (default $1) and `anthropic_monthly_usd` (default $15).
- **SerpApi**: `SERPAPI_API_KEY`. Daily search cap `api_budget.serpapi_daily_searches`.
- **Job-alert email**: create LinkedIn / Indeed / Glassdoor alerts that go to your Gmail. With the
  Google sign-in below (Gmail read-only) nothing else is needed. Without it, set `ALERTS_IMAP_USER` and
  an app password in `ALERTS_IMAP_PASSWORD` (Google Account > Security > App passwords).
- **Google Sheets + Drive** (your own Google account, about 5 minutes once):
  1. Create a Google Cloud project: https://console.cloud.google.com/projectcreate
  2. Enable the Sheets, Drive and Gmail APIs:
     https://console.cloud.google.com/apis/library/sheets.googleapis.com ,
     https://console.cloud.google.com/apis/library/drive.googleapis.com and
     https://console.cloud.google.com/apis/library/gmail.googleapis.com
  3. Google Auth Platform > Get started (https://console.cloud.google.com/auth/overview): app name
     "Job Agent", your email, audience **External**. Then Audience > **Publish app** (otherwise the
     sign-in expires every 7 days; Google shows an "unverified app" warning for your own app, which is
     expected: click Advanced > Go to Job Agent).
  4. Clients > Create client > **Desktop app** (https://console.cloud.google.com/auth/clients), download
     the JSON, save it as `secrets/google_oauth_client.json`.
  5. `python -m job_agent google-login`: signs you in, creates the "SWE Application Tracker" sheet with
     every tab and a Drive folder for submitted resume PDFs, and writes the ids to `.env`. The app can
     only see files it created (drive.file scope). It also asks for **read-only Gmail** (see below);
     `google-login --no-gmail` leaves that out. Check it any time with `python -m job_agent gmail-test`.
  Without Google, the tracker is written to `data/exports/*.csv`.

## Automatic updates (Windows)

`scripts\install-updater.ps1` (run by the installer, or once by hand) registers the
`JobAgentUpdate` task. Every hour it fetches `main`; when there is a new version it waits until no
application is mid-way, pulls, reinstalls dependencies if they changed, runs the test suite,
restarts the agent and checks the dashboard answers. If any step fails it returns to the previous
version and restarts that. It never touches `data\`, `.env` or `secrets\`, and it skips the update
if the code folder has local edits. Log: `data\logs\update.log`. Update now:
`powershell -ExecutionPolicy Bypass -File scripts\update-windows.ps1`. Turn off:
`Unregister-ScheduledTask -TaskName JobAgentUpdate -Confirm:$false`.

## On-call agent

The agent watches itself so a bug does not silently cost hours of applications. Every 5 minutes, whether
or not anything was sent recently, it checks for active blockages:

| Blockage | What it looks at | Fixed on the spot by |
|---|---|---|
| scans failing again and again | 2+ failed cycles (or failed phases: re-checking, discovery, matching) in a row, with the traceback | starting a scan now; restarting the scan loop if it died |
| apply loop crashing | 3+ crashes in a row | restarting the browsers |
| browsers idle | jobs ready on sites that are not resting, but nothing started for 15 minutes | freeing stuck applications and claims, removing a leftover update pause, restarting the browsers |
| stale scans | no scan finished for more than two intervals + 15 minutes | starting a scan; restarting the scan loop |
| work stuck behind a resting site | all ready jobs, or 90%+ of them (20+) are on sites resting after CAPTCHAs or errors | scanning for jobs on other sites |
| a repeating error | the same error 5+ times in an hour | (none) |

Each finding and action goes to the activity list (kind `oncall`) and the dashboard's **On-call** tile.
`python -m job_agent oncall check` shows what the checks see right now; `oncall status` shows the last
check, any fix on probation and the recent history.

**Reports.** Every 2 hours (`oncall.report_every_minutes`) the on-call agent runs the same checks as
`python -m job_agent diagnose` and sums them up as **healthy**, **slowed** or **blocked** in one sentence:
what was sent, how busy the browsers were, what holds the ready queue. Claude (`report_model`, default
sonnet) also reads the full report for problems the fixed checks don't know about. An issue it calls a likely
code bug in two reports in a row goes to the fixer below, like any other blockage. Where to see it:

- the dashboard's **On-call report** card (latest report, issues, a strip of the last 12 reports);
- a Windows notification when things get worse, recover or a new problem appears (not every 2 hours);
- optional phone push: set `oncall.notify_url` to an [ntfy](https://ntfy.sh) topic only you know (install the
  ntfy app and subscribe to it). Only the one-line headline is sent;
- `data\oncall\reports\` keeps a week of full reports; `python -m job_agent oncall report` makes one now.

**Version checkpoints.** Each time the agent starts, the code version it runs is recorded. Every 3 hours
(`checkpoint_every_minutes`) a checkpoint stores each recent version's own live numbers: success rate (sent /
tries not stopped by a CAPTCHA), sends per hour, error rate, and the CAPTCHA rate for information. When the
running version has 40+ tries over 3+ hours and is clearly worse than the previous version with enough data
(success down by a quarter and 8+ points, or errors up 10+ points, both statistically clear), the on-call agent
rolls the code back to that version through the same CI path. Claude Code writes up which change most likely
caused it in `docs/regressions/`. Those lessons are shown to every later fix, so the same mistake is not
repeated. CAPTCHA rates never decide a rollback. Limits: 1 rollback a day, once per version, never to a version
from before the checkpoints existed. See them with `python -m job_agent oncall versions` or on the On-call card.
Turn it off with `rollback_enabled: false`.

**Escalation.** A blockage that is probably in the code (an exception, sites resting because applications
there fail rather than CAPTCHAs, a hang) and is still there after the on-the-spot fixes (2 to 4 checks)
goes to Claude Code (`oncall.model`, default opus, on your subscription). It runs in its own process, in a
separate copy of the code under `data\oncall\wt\` (your code folder is never edited), may only read and
edit files and run the tests, and returns a diagnosis. If the cause is outside the code (a site is down,
a usage limit, a question only you can answer) it changes nothing and says so in the activity list.

**Guardrails for shipping without you** (`job_agent/oncall/guards.py`):

- at most 300 changed lines in 8 files; one commit directly on top of main;
- no changes to `.github/`, `scripts/`, `job_agent/oncall/`, `pyproject.toml`, employer policies, data or
  secrets; no changed line that touches a safety rail (live mode, kill switch, daily and per-company
  limits, submit-clicked marker, CAPTCHA handling, attestation, redaction, AI budgets);
- no deleted or skipped tests, no changed assertions; a new regression test that **fails on the old code**
  and passes with the fix; the whole suite passes on this PC;
- then CI (`.github/workflows/oncall-ship.yml`) checks the commit again with **main's** copy of the
  guardrails, runs the tests on Windows and Linux, and only then fast-forwards main;
- the self-update installs it at once (tests again, restart, and back to the previous version if the agent
  does not start or stops answering within a minute; that version is then skipped, `data\update.bad`);
- the fix is on probation for 60 minutes: if the same blockage returns, a new repeating error starts, or
  the update was rolled back, the fix is reverted the same way and that problem is marked as needing you.

A fix that fails any guardrail, or that Claude rates high risk, is pushed to `oncall-review/<incident>` for
you and nothing is installed. Limits: 3 fixes a day, 2 tries per problem, one at a time.

Settings (`data/settings.yaml`, section `oncall`): `enabled`, `auto_fix` (false = diagnose and report
only), `auto_ship` (false = every fix goes to an `oncall-review/` branch), `model`, `max_fixes_per_day`,
`max_tries_per_problem`, `max_changed_lines`, `max_changed_files`, `require_failing_test`,
`probation_minutes`, `idle_minutes`, `report_every_minutes`, `report_ai`, `report_model`, `notify_url`,
`notify_every_report`.

**One-time setup.** `python -m job_agent oncall doctor` checks every prerequisite: Claude Code signed in,
git able to push `oncall/` branches without a prompt (run the `git push --dry-run` it prints once and sign
in), the CI workflow present, and the `JobAgentUpdate` task. If main has branch protection that blocks
pushes from GitHub Actions, allow the `github-actions` app to push, or set `auto_ship: false`.

## Email verification codes (Gmail, read-only)

Some portals email a code or a confirmation link in the middle of an application (Greenhouse's
"security code", Workday account activation). With Gmail connected the app:

- searches only mail from that portal's sending domain (e.g. greenhouse-mail.io for Greenhouse) or
  naming that employer, received after this application started;
- types the code into that same site (or opens the link in the same browser session), then submits;
- never logs, stores or syncs the message or the code; the activity log only says which domain it came from.

The scope is gmail.readonly: the app cannot send, delete or change email. Without Gmail, those
applications go to "Needs you" with the reason, and everything else keeps going.

## Other forms for the same job

Ashby and Lever show bot checks on a large share of applications; Greenhouse and Workday rarely do. The
agent never works around a check. Instead it sends more of the volume where checks don't appear:

- **Queue order.** Within a match tier, jobs go first on the sites with the best measured share of clean
  sends over the last 3 days (Greenhouse, Workday, then Lever, Ashby until there is data).
- **Other forms.** For queued jobs on a check-heavy site, and for jobs a check already stopped, the agent
  looks (once a day per job) for the same role on another of the employer's forms: a copy it already found
  on another board, any other application link a job board listed, the employer's other boards in the
  registry (by company name), or a Greenhouse board under the company's name (whose board name must match).
  When one is found the job moves there and goes out on the next free browser; the old form is kept in the
  job's history and the other copy is linked, so the role is only ever sent once. When a check stops a job,
  the same lookup runs at once. `verification.reroute: false` turns this off.
- **More boards.** Workday career sites linked from the new-grad lists are added to the registry and
  scanned (about 300 sites ship with this version); a posting read in full in the last 20 hours is not
  read again, so a scan of all of them stays short. The pause between two submissions to one site counts
  each employer's Workday site separately.

## Workday

Workday career sites are polled through the JSON the site itself uses (registry key `workday`,
slug `tenant/wdN/Site`, e.g. `salesforce/wd12/External_Career_Site`; sites seen in job-alert links
are added automatically, and sites that answer 404 are switched off). Applying signs in with the
saved login for that employer or creates one (email from your profile, a generated password saved
under Logins), handles the emailed verification link through Gmail, uploads your resume, fills
work history and education from your profile and every question through the same answer rules as
other forms, then submits. To check some by hand first, set `workday_review_first` to N: the first N
Workday applications then stop at the Review page under "Needs you" (sign in with the saved login,
check, press Submit). A Workday account you already had shows up as "add its password
under Logins".

## Portal logins

When an employer portal needs an account, the login is saved so you can sign in later:

- the password goes to **Windows Credential Manager** (Control Panel > Credential Manager > Windows
  Credentials, entries named `JobAgent:<portal host>`), through `keyring`. On a machine with no
  credential store it goes to `data/secrets/portal_passwords.json` (owner-only), never anywhere else;
- the database keeps the portal, username and which applications used it;
- the dashboard's **Logins** tab lists them with a "Show password" button (only on this PC unless a
  dashboard token is set), and each application's details show its login;
- the Sheet's last column shows the portal and username, never the password.

You can also save logins you already have (Logins tab > Add a login), so applications there use them.
`python -m job_agent accounts` lists them in the terminal.

## Data

`JOB_AGENT_DATA_DIR` (default `./data`) holds settings, your profile, resumes, tailored resume
versions (`resumes/tailored/`, never overwriting the original), screenshots and the SQLite database.
Back it up; never commit it.
