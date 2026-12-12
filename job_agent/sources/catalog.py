"""Catalog of every requested source and how it is covered.

status:
  adapter     - a direct adapter exists in this repo (see `adapter`)
  indirect    - covered through Google Jobs search and/or job-alert emails, then
                resolved to the employer ATS (board itself is never automated)
  planned     - feasible through a public API/feed; adapter not written yet
  unverified  - access method not yet researched or verified

`submit` describes how applications for listings from this source are sent.
Keep docs/SOURCES.md in sync: `python -m job_agent sources --markdown`.
"""
from __future__ import annotations

EMPLOYER = "Applies on the employer's ATS after resolution"
NO_BOT = "Site terms prohibit scraping/bots; never automated directly"

CATALOG: list[dict] = [
    # ---------------- general boards
    {"name": "LinkedIn Jobs", "cat": "General", "status": "indirect", "adapter": "google_jobs, email_alerts",
     "submit": EMPLOYER, "limit": NO_BOT + ". Fresh LinkedIn postings arrive via Google Jobs and LinkedIn Job Alert emails."},
    {"name": "Indeed", "cat": "General", "status": "indirect", "adapter": "google_jobs, email_alerts",
     "submit": EMPLOYER, "limit": NO_BOT + "; public publisher API was retired."},
    {"name": "ZipRecruiter", "cat": "General", "status": "indirect", "adapter": "google_jobs, email_alerts",
     "submit": EMPLOYER, "limit": "Search API is for publisher partners only."},
    {"name": "Glassdoor", "cat": "General", "status": "indirect", "adapter": "google_jobs, email_alerts",
     "submit": EMPLOYER, "limit": NO_BOT + "."},
    {"name": "Google Jobs", "cat": "General", "status": "adapter", "adapter": "google_jobs", "submit": EMPLOYER,
     "limit": "Needs SERPAPI_API_KEY (paid tiers; free tier is small)."},
    {"name": "Monster", "cat": "General", "status": "indirect", "adapter": "google_jobs, email_alerts", "submit": EMPLOYER,
     "limit": "No public search API."},
    {"name": "CareerBuilder", "cat": "General", "status": "indirect", "adapter": "google_jobs", "submit": EMPLOYER,
     "limit": "No public search API."},
    {"name": "SimplyHired", "cat": "General", "status": "indirect", "adapter": "google_jobs", "submit": EMPLOYER,
     "limit": "No public search API."},
    {"name": "Lensa", "cat": "General", "status": "indirect", "adapter": "google_jobs", "submit": EMPLOYER,
     "limit": "No public search API."},
    {"name": "Jooble", "cat": "General", "status": "planned", "adapter": "", "submit": EMPLOYER,
     "limit": "Has a REST API with free key; adapter in milestone 2."},
    {"name": "Adzuna", "cat": "General", "status": "adapter", "adapter": "adzuna", "submit": EMPLOYER,
     "limit": "Needs free ADZUNA_APP_ID/ADZUNA_APP_KEY."},
    {"name": "Handshake", "cat": "General", "status": "indirect", "adapter": "email_alerts", "submit": EMPLOYER,
     "limit": "Login-only student network; covered through its alert emails."},
    {"name": "Jobright", "cat": "General", "status": "indirect", "adapter": "email_alerts", "submit": EMPLOYER,
     "limit": "No public API; aggregates employer ATS postings, which are covered directly."},
    {"name": "HiringCafe", "cat": "General", "status": "indirect", "adapter": "greenhouse, lever, ashby, ...",
     "submit": EMPLOYER, "limit": "Aggregates employer ATS boards; the same boards are polled directly."},
    {"name": "Simplify Jobs", "cat": "General", "status": "indirect", "adapter": "email_alerts, ATS adapters",
     "submit": EMPLOYER, "limit": "No public API; aggregates employer ATS postings."},
    {"name": "CareerHound", "cat": "General", "status": "unverified", "adapter": "", "submit": "", "limit": "Not researched yet."},
    {"name": "Talent.com", "cat": "General", "status": "indirect", "adapter": "google_jobs", "submit": EMPLOYER,
     "limit": "Feed access is partner-only."},
    {"name": "USAJOBS", "cat": "General", "status": "adapter", "adapter": "usajobs",
     "submit": "Discovery only: federal applications need a login.gov account and agency questionnaires",
     "limit": "Needs free USAJOBS_API_KEY."},
    {"name": "WayUp", "cat": "General", "status": "indirect", "adapter": "google_jobs", "submit": EMPLOYER,
     "limit": "No public API."},
    # ---------------- tech
    {"name": "Dice", "cat": "Tech", "status": "indirect", "adapter": "google_jobs, email_alerts", "submit": EMPLOYER,
     "limit": "No public API."},
    {"name": "Built In / Built In NYC", "cat": "Tech", "status": "indirect", "adapter": "google_jobs, email_alerts",
     "submit": EMPLOYER, "limit": "No public API; listings link to employer ATS."},
    {"name": "Wellfound", "cat": "Tech", "status": "indirect", "adapter": "email_alerts", "submit": EMPLOYER,
     "limit": NO_BOT + "; applying requires a Wellfound login."},
    {"name": "Y Combinator Work at a Startup", "cat": "Tech", "status": "indirect", "adapter": "ashby, greenhouse, lever",
     "submit": EMPLOYER, "limit": "Login-only; most YC companies post on Ashby/Lever/Greenhouse, polled directly."},
    {"name": "Welcome to the Jungle", "cat": "Tech", "status": "unverified", "adapter": "", "submit": "", "limit": "Not researched yet."},
    {"name": "Hacker News Who Is Hiring", "cat": "Tech", "status": "adapter", "adapter": "hn_whoishiring",
     "submit": EMPLOYER, "limit": "Monthly thread; email-only postings are skipped (no form to submit)."},
    {"name": "Reddit hiring threads (r/csMajors, r/cscareerquestions, r/NYCjobs...)", "cat": "Tech", "status": "adapter",
     "adapter": "reddit_hiring", "submit": EMPLOYER,
     "limit": "Public RSS; employer job-board links in posts are added to the scanned boards."},
    {"name": "Blind", "cat": "Tech", "status": "skipped", "adapter": "", "submit": "",
     "limit": "Login required; not read."},
    {"name": "Levels.fyi Jobs", "cat": "Tech", "status": "unverified", "adapter": "", "submit": "", "limit": "No known public API."},
    {"name": "TechFetch", "cat": "Tech", "status": "unverified", "adapter": "", "submit": "", "limit": "Not researched yet."},
    {"name": "CyberCoders", "cat": "Tech", "status": "unverified", "adapter": "", "submit": "", "limit": "Recruiter site; not researched yet."},
    {"name": "DevITJobs", "cat": "Tech", "status": "planned", "adapter": "", "submit": EMPLOYER, "limit": "Check for XML feed."},
    {"name": "Authentic Jobs", "cat": "Tech", "status": "unverified", "adapter": "", "submit": "", "limit": "Not researched yet."},
    {"name": "AI Jobs / AI Jobs Board", "cat": "Tech", "status": "unverified", "adapter": "", "submit": "", "limit": "Not researched yet."},
    {"name": "Python.org Job Board", "cat": "Tech", "status": "planned", "adapter": "", "submit": EMPLOYER,
     "limit": "Public RSS feed; adapter in milestone 2."},
    # ---------------- remote
    {"name": "Remote OK", "cat": "Remote", "status": "adapter", "adapter": "remoteok", "submit": EMPLOYER,
     "limit": "Attribution required (kept in tracker)."},
    {"name": "Remotive", "cat": "Remote", "status": "adapter", "adapter": "remotive", "submit": EMPLOYER,
     "limit": "Max ~4 calls/day; listings delayed 24h."},
    {"name": "We Work Remotely", "cat": "Remote", "status": "planned", "adapter": "", "submit": EMPLOYER,
     "limit": "Public RSS feeds; adapter in milestone 2."},
    {"name": "Himalayas", "cat": "Remote", "status": "planned", "adapter": "", "submit": EMPLOYER, "limit": "Public JSON API; milestone 2."},
    {"name": "Working Nomads", "cat": "Remote", "status": "planned", "adapter": "", "submit": EMPLOYER, "limit": "Public JSON feed; milestone 2."},
    {"name": "RemoteHunter, Remote.co, Jobspresso, JustRemote, NoDesk, Remote.io, Remotely.jobs, Career Vault, "
             "Remote Rocketship, 4 Day Week", "cat": "Remote", "status": "unverified", "adapter": "", "submit": "",
     "limit": "Feeds to be checked one by one in milestone 2."},
    {"name": "FlexJobs, Arc", "cat": "Remote", "status": "unverified", "adapter": "", "submit": "",
     "limit": "Paid/login membership sites."},
    # ---------------- finance
    {"name": "eFinancialCareers", "cat": "Finance", "status": "indirect", "adapter": "google_jobs, email_alerts",
     "submit": EMPLOYER, "limit": "No public API."},
    {"name": "Quant/fintech employers (Jane Street, HRT, Jump, Tower, Two Sigma, DRW, ...)", "cat": "Finance",
     "status": "adapter", "adapter": "greenhouse, lever, ashby + registry", "submit": EMPLOYER,
     "limit": "Firms on custom career sites need dedicated adapters (milestone 3)."},
    {"name": "Quant Finance Jobs, QuantConnect Jobs", "cat": "Finance", "status": "unverified", "adapter": "", "submit": "",
     "limit": "Not researched yet."},
    {"name": "Selby Jennings, Oxford Knight, Harrington Starr, Options Group, Huxley, Motion Recruitment, Robert Half",
     "cat": "Finance", "status": "unverified", "adapter": "", "submit": "",
     "limit": "Recruiting agencies; listings are usually anonymised, so they cannot be resolved to employers."},
    {"name": "Hired", "cat": "Finance", "status": "unverified", "adapter": "", "submit": "", "limit": "Check whether service still operates."},
    # ---------------- ATS
    {"name": "Greenhouse", "cat": "ATS", "status": "adapter", "adapter": "greenhouse", "submit": "Browser worker (milestone 1)",
     "limit": "Some boards show a CAPTCHA at submit: recorded as BLOCKED."},
    {"name": "Lever", "cat": "ATS", "status": "adapter", "adapter": "lever", "submit": "Browser worker (milestone 1)",
     "limit": "Many Lever forms use hCaptcha: recorded as BLOCKED."},
    {"name": "Ashby", "cat": "ATS", "status": "adapter", "adapter": "ashby", "submit": "Browser worker (milestone 1)",
     "limit": "Some boards use reCAPTCHA: recorded as BLOCKED."},
    {"name": "SmartRecruiters", "cat": "ATS", "status": "adapter", "adapter": "smartrecruiters", "submit": "Planned (milestone 2)", "limit": ""},
    {"name": "Workable", "cat": "ATS", "status": "adapter", "adapter": "workable", "submit": "Planned (milestone 2)", "limit": ""},
    {"name": "Workday", "cat": "ATS", "status": "active", "adapter": "workday",
     "submit": "Creates a candidate account per employer (saved under Logins), then fills the wizard; the first few wait for you at Review",
     "limit": "Career-site JSON per employer; new employer sites are learned from job-alert links."},
    {"name": "iCIMS, Jobvite, BambooHR, Rippling, Pinpoint, Recruitee, Breezy HR, Teamtailor, Oracle Recruiting, "
             "SAP SuccessFactors, ADP", "cat": "ATS", "status": "planned", "adapter": "", "submit": "Milestone 3",
     "limit": "Each needs its own adapter; several require candidate accounts."},
]
