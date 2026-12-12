# Job Agent

[![tests](https://github.com/achaiko1/autoapplier/actions/workflows/tests.yml/badge.svg)](https://github.com/achaiko1/autoapplier/actions/workflows/tests.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

A self-hosted agent that finds fresh entry-level software roles, qualifies them against your
rules, and submits applications on the employer's own application form (Greenhouse, Lever, Ashby,
Workday), logging every attempt to Google Sheets. Anything it cannot answer truthfully from your
confirmed profile goes to an exception queue instead of being guessed.

## Highlights

- **50+ catalogued job sources** behind one plugin interface: public ATS board APIs, open feeds, curated
  new-grad lists, Google Jobs and job-alert emails, deduplicated across sources and resolved to
  the employer's own posting.
- **Explainable qualification**: hard eligibility gates, then a 100-point score (title family,
  seniority, map-drawn location regions, freshness, resume match) with a stored rationale.
- **Grounded answers only**: every form answer is traced to the candidate's confirmed profile or a
  deterministic rule, with per-field provenance (`candidate`, `deterministic`, `ai_assisted`,
  `ai_generated`). Nothing is invented; unknowns go to a review queue.
- **Per-role resume tailoring** that edits the candidate's own PDF in place (reorder and reword
  only; employers, dates, numbers and tools never change), plus optional grounded cover letters.
- **Policy-aware AI use**: reads each employer's attestation wording and switches that job to
  deterministic or hand-off mode when the employer restricts AI or automation.
- **Respects the web**: per-host rate limits, an identifiable user agent, no scraping of sites
  that forbid it, and CAPTCHAs or login walls are never bypassed.
- **Runs unattended** with a FastAPI dashboard, a scheduler, a kill switch, dry-run by default,
  SQLite (WAL) as the source of truth and Google Sheets/Drive as a mirror.
- **Tested** on Windows and Linux in CI (about 200 pytest tests).

## Architecture

```mermaid
flowchart LR
    subgraph Discover
        S1[ATS board APIs<br/>Greenhouse, Lever, Ashby,<br/>SmartRecruiters, Workable]
        S2[Feeds and search APIs<br/>Remote OK, HN, USAJOBS,<br/>Adzuna, SerpApi]
        S3[Job-alert emails<br/>IMAP / Gmail read-only]
    end
    S1 & S2 & S3 --> R[Resolver<br/>listing to employer ATS page]
    R --> Q[Qualify<br/>gates, geo regions,<br/>seniority, resume match]
    Q --> DB[(SQLite WAL<br/>source of truth)]
    DB --> A[Apply worker<br/>Playwright browser]
    P[Candidate profile<br/>+ resume] --> AE[Answer engine<br/>+ attestation policy]
    AE --> A
    T[Tailor + cover letter<br/>optional Claude] --> A
    A --> DB
    A -->|needs a human| H[Needs-you queue<br/>hand-off]
    DB --> GS[Google Sheets / Drive mirror]
    SCH[Scheduler] -.drives.-> Discover & Q & A
    WEB[FastAPI dashboard] <--> DB
```

| Package | Responsibility |
|---|---|
| `job_agent/sources/` | Source plugin registry and adapters for ATS boards, feeds, curated lists and aggregators |
| `job_agent/resolver.py` | Maps an aggregator listing to the employer's own application page |
| `job_agent/qualify/` | Title normalization, eligibility gates, geocoding and region matching, scoring, resume match |
| `job_agent/profile/` | Resume parsing, answer engine, attestation policy, tailoring, cover letters, optional LLM |
| `job_agent/apply/` | Playwright form filling (generic ATS and Workday), verification detection, hand-off, PDF output |
| `job_agent/tracking/` | Google Sheets and Drive mirror, Gmail filters, one-time Google sign-in |
| `job_agent/pipeline.py`, `scheduler.py` | The discover, qualify, apply, sync loop and its limits |
| `job_agent/db.py`, `config.py`, `models.py` | SQLite persistence and typed YAML configuration (pydantic) |
| `job_agent/web/` | Dashboard and JSON API |
| `job_agent/redact.py`, `usage.py`, `http.py` | Secret redaction in logs, API spend guard, polite shared HTTP client |

**Stack:** Python 3.11+, Playwright, FastAPI, pydantic, SQLite, shapely, pypdf/pdfplumber,
gspread, optional Anthropic Claude (API or Claude Code CLI).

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

## Configuration

Your personal data never lives in the repository. On first run the agent copies the
sample files into the git-ignored `data/` folder, where you edit them:

| Sample file | Copied to | What it holds |
|---|---|---|
| [`.env.example`](.env.example) | `.env` | API keys and credentials (all optional) |
| [`config/settings.default.yaml`](config/settings.default.yaml) | `data/settings.yaml` | Sources, schedule, limits, location regions, scoring, AI backend and budgets |
| [`config/candidate_profile.template.yaml`](config/candidate_profile.template.yaml) | `data/candidate_profile.yaml` | Your contact details, eligibility facts and disclosures; every fact starts unconfirmed |
| [`config/companies.yaml`](config/companies.yaml) | `data/companies.yaml` | Employer boards to watch |
| [`config/employer_policies.yaml`](config/employer_policies.yaml) | read in place | Known employer AI and automation policies |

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

## Responsible use

This project automates filling out forms with the candidate's own, confirmed information. It is
built to stay within the rules of the sites it touches: it uses public, documented job-board APIs,
never scrapes or automates sites whose terms forbid it (such as LinkedIn and Indeed), never
bypasses CAPTCHAs or login walls, rate-limits every host, follows each employer's stated AI and
automation policy, and runs in dry-run mode until you turn live submissions on. You are responsible
for every application sent in your name.

## License

[MIT](LICENSE)
