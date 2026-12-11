# Job Agent

A self-hosted agent that finds fresh entry-level software roles, qualifies them against your
rules, and submits applications on the employer's own application form (Greenhouse, Lever, Ashby),
logging every attempt to Google Sheets. Anything it cannot answer truthfully from your confirmed
profile goes to an exception queue instead of being guessed.

## What it does

1. **Discover** every 15–30 minutes from public ATS job boards (Greenhouse, Lever, Ashby,
   SmartRecruiters, Workable), feeds (Remote OK, Remotive, HN Who's Hiring, USAJOBS, Adzuna),
   Google Jobs via SerpApi (LinkedIn / Indeed / Glassdoor coverage) and job-alert emails.
   LinkedIn and Indeed are never scraped or automated; their listings are resolved to the
   employer's own application page. See [docs/SOURCES.md](docs/SOURCES.md).
2. **Qualify** by title family, seniority (0–3 years, stretch roles allowed), location priority
   (map-drawn regions, radius circles, remote scope) and freshness, then dedupe across sources.
3. **Apply** with a real browser: answers come from rules over your confirmed profile, the resume is
   tailored per role (reorder and reword only; numbers, dates, employers and tools never change),
   and a grounded cover letter is attached when a form asks for one. CAPTCHAs and login walls are
   never bypassed: those jobs are marked Blocked.
4. **Track** each attempt in Google Sheets (tabs per outcome, daily stats, private link to the exact
   resume PDF submitted) and in a local SQLite database that survives restarts.

## Quick start (Windows)

In PowerShell, from the folder you cloned:

```powershell
git clone https://github.com/achaiko1/AutoApplier; cd AutoApplier
powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1 -DataBundle "$HOME\Downloads\job-agent-data.zip" -KeepAwake
```

It installs everything into `.venv`, imports your profile bundle (optional), registers a
**JobAgent** scheduled task that starts the agent in the background at every log-on and restarts
it if it stops, and opens the dashboard at http://127.0.0.1:8000. Details in
[docs/OPERATIONS.md](docs/OPERATIONS.md#windows).

## Quick start (macOS / Linux)

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e .
playwright install chromium        # or set JOB_AGENT_BROWSER_CHANNEL=chrome
cp .env.example .env               # fill in what you have; everything is optional
python -m job_agent setup          # creates data/ with settings + profile templates
python -m job_agent resume add ~/Documents/resume.pdf
python -m job_agent serve          # dashboard at http://127.0.0.1:8000
```

In the dashboard: fill in the Profile tab (every legal/eligibility fact must be confirmed
individually), draw your regions on the Locations map, press **Start**. The agent runs in dry-run
mode (fills forms, never submits) until you enable live submissions with the confirmation phrase.

## AI writing (optional)

`settings.yaml -> llm.backend`:

| backend | cost | what it does |
|---|---|---|
| `claude_code` (default) | your Claude subscription | runs `claude -p` locally with no tools; when the plan's usage limit is hit, applications pause until the reset while discovery continues |
| `none` | free | reorder-only tailoring, template cover letter built from your resume bullets, open-ended questions go to the exception queue |
| `api` | ~$0.30–0.50/day at 100 applications with Haiku | Anthropic API key, hard daily/monthly caps in `api_budget` |

## Employer AI and automation policies

Filling a form with your own facts through a browser is administrative automation, not AI-written
content, and the agent keeps the two apart:

- Every submitted answer carries its **provenance**: `candidate` (your profile, saved answers, your
  original resume), `deterministic` (fixed rules over your data, tracker history), `ai_assisted`
  (an LLM refined your material or picked which fact a question asks for), `ai_generated` (an LLM
  wrote new text). It is shown per field in the dashboard and summarised in the Sheet.
- Before producing any content, the agent reads each attestation's exact wording (form questions,
  their help text, certification text in the form, and linked employer guidelines in
  `config/employer_policies.yaml`) and derives only the restriction it states:
  - no restriction: **assisted** mode (AI where configured);
  - "don't use AI to write answers" / "no AI": **deterministic** mode for that job: original resume,
    no LLM text, answers only from your data and saved answers;
  - "complete/submit it yourself, no automated tools": **preserve** mode: the form is prepared but
    not submitted, and it appears under *Needs you* with the employer's wording and a direct link.
- Attestations are completed only when the statement is true for that application (for example
  "I did not use AI to write my responses" after a deterministic fill). A "did you use AI?"
  question is answered with what actually happened. A job that needs you never stops the others.
- `application_mode: deterministic` turns AI content off everywhere.

## Commands

```
python -m job_agent serve [--host 127.0.0.1 --port 8000] [--no-scheduler]
python -m job_agent discover | qualify | run --dry-run --limit 5 | sync | review | status
python -m job_agent start | pause | stop
python -m job_agent live on | off
python -m job_agent ai-test          # checks the AI backend
python -m job_agent sources --markdown
```

Kill switch: create the file `data/KILL` to stop all applying immediately.

More: [docs/OPERATIONS.md](docs/OPERATIONS.md).

## Tests

```bash
python -m pytest -q
```
