| Source | Category | Status | Adapter | Applications | Notes |
|---|---|---|---|---|---|
| LinkedIn Jobs | General | indirect | google_jobs, email_alerts | Applies on the employer's ATS after resolution | Site terms prohibit scraping/bots; never automated directly. Fresh LinkedIn postings arrive via Google Jobs and LinkedIn Job Alert emails. |
| Indeed | General | indirect | google_jobs, email_alerts | Applies on the employer's ATS after resolution | Site terms prohibit scraping/bots; never automated directly; public publisher API was retired. |
| ZipRecruiter | General | indirect | google_jobs, email_alerts | Applies on the employer's ATS after resolution | Search API is for publisher partners only. |
| Glassdoor | General | indirect | google_jobs, email_alerts | Applies on the employer's ATS after resolution | Site terms prohibit scraping/bots; never automated directly. |
| Google Jobs | General | adapter | google_jobs | Applies on the employer's ATS after resolution | Needs SERPAPI_API_KEY (paid tiers; free tier is small). |
| Monster | General | indirect | google_jobs, email_alerts | Applies on the employer's ATS after resolution | No public search API. |
| CareerBuilder | General | indirect | google_jobs | Applies on the employer's ATS after resolution | No public search API. |
| SimplyHired | General | indirect | google_jobs | Applies on the employer's ATS after resolution | No public search API. |
| Lensa | General | indirect | google_jobs | Applies on the employer's ATS after resolution | No public search API. |
| Jooble | General | planned |  | Applies on the employer's ATS after resolution | Has a REST API with free key; adapter in milestone 2. |
| Adzuna | General | adapter | adzuna | Applies on the employer's ATS after resolution | Needs free ADZUNA_APP_ID/ADZUNA_APP_KEY. |
| Handshake | General | indirect | email_alerts | Applies on the employer's ATS after resolution | Login-only student network; covered through its alert emails. |
| Jobright | General | indirect | email_alerts | Applies on the employer's ATS after resolution | No public API; aggregates employer ATS postings, which are covered directly. |
| HiringCafe | General | indirect | greenhouse, lever, ashby, ... | Applies on the employer's ATS after resolution | Aggregates employer ATS boards; the same boards are polled directly. |
| Simplify Jobs | General | indirect | email_alerts, ATS adapters | Applies on the employer's ATS after resolution | No public API; aggregates employer ATS postings. |
| CareerHound | General | unverified |  |  | Not researched yet. |
| Talent.com | General | indirect | google_jobs | Applies on the employer's ATS after resolution | Feed access is partner-only. |
| USAJOBS | General | adapter | usajobs | Discovery only: federal applications need a login.gov account and agency questionnaires | Needs free USAJOBS_API_KEY. |
| WayUp | General | indirect | google_jobs | Applies on the employer's ATS after resolution | No public API. |
| Dice | Tech | indirect | google_jobs, email_alerts | Applies on the employer's ATS after resolution | No public API. |
| Built In / Built In NYC | Tech | indirect | google_jobs, email_alerts | Applies on the employer's ATS after resolution | No public API; listings link to employer ATS. |
| Wellfound | Tech | indirect | email_alerts | Applies on the employer's ATS after resolution | Site terms prohibit scraping/bots; never automated directly; applying requires a Wellfound login. |
| Y Combinator Work at a Startup | Tech | indirect | ashby, greenhouse, lever | Applies on the employer's ATS after resolution | Login-only; most YC companies post on Ashby/Lever/Greenhouse, polled directly. |
| Welcome to the Jungle | Tech | unverified |  |  | Not researched yet. |
| Hacker News Who Is Hiring | Tech | adapter | hn_whoishiring | Applies on the employer's ATS after resolution | Monthly thread; email-only postings are skipped (no form to submit). |
| Levels.fyi Jobs | Tech | unverified |  |  | No known public API. |
| TechFetch | Tech | unverified |  |  | Not researched yet. |
| CyberCoders | Tech | unverified |  |  | Recruiter site; not researched yet. |
| DevITJobs | Tech | planned |  | Applies on the employer's ATS after resolution | Check for XML feed. |
| Authentic Jobs | Tech | unverified |  |  | Not researched yet. |
| AI Jobs / AI Jobs Board | Tech | unverified |  |  | Not researched yet. |
| Python.org Job Board | Tech | planned |  | Applies on the employer's ATS after resolution | Public RSS feed; adapter in milestone 2. |
| Remote OK | Remote | adapter | remoteok | Applies on the employer's ATS after resolution | Attribution required (kept in tracker). |
| Remotive | Remote | adapter | remotive | Applies on the employer's ATS after resolution | Max ~4 calls/day; listings delayed 24h. |
| We Work Remotely | Remote | planned |  | Applies on the employer's ATS after resolution | Public RSS feeds; adapter in milestone 2. |
| Himalayas | Remote | planned |  | Applies on the employer's ATS after resolution | Public JSON API; milestone 2. |
| Working Nomads | Remote | planned |  | Applies on the employer's ATS after resolution | Public JSON feed; milestone 2. |
| RemoteHunter, Remote.co, Jobspresso, JustRemote, NoDesk, Remote.io, Remotely.jobs, Career Vault, Remote Rocketship, 4 Day Week | Remote | unverified |  |  | Feeds to be checked one by one in milestone 2. |
| FlexJobs, Arc | Remote | unverified |  |  | Paid/login membership sites. |
| eFinancialCareers | Finance | indirect | google_jobs, email_alerts | Applies on the employer's ATS after resolution | No public API. |
| Quant/fintech employers (Jane Street, HRT, Jump, Tower, Two Sigma, DRW, ...) | Finance | adapter | greenhouse, lever, ashby + registry | Applies on the employer's ATS after resolution | Firms on custom career sites need dedicated adapters (milestone 3). |
| Quant Finance Jobs, QuantConnect Jobs | Finance | unverified |  |  | Not researched yet. |
| Selby Jennings, Oxford Knight, Harrington Starr, Options Group, Huxley, Motion Recruitment, Robert Half | Finance | unverified |  |  | Recruiting agencies; listings are usually anonymised, so they cannot be resolved to employers. |
| Hired | Finance | unverified |  |  | Check whether service still operates. |
| Greenhouse | ATS | adapter | greenhouse | Browser worker (milestone 1) | Some boards show a CAPTCHA at submit: recorded as BLOCKED. |
| Lever | ATS | adapter | lever | Browser worker (milestone 1) | Many Lever forms use hCaptcha: recorded as BLOCKED. |
| Ashby | ATS | adapter | ashby | Browser worker (milestone 1) | Some boards use reCAPTCHA: recorded as BLOCKED. |
| SmartRecruiters | ATS | adapter | smartrecruiters | Planned (milestone 2) |  |
| Workable | ATS | adapter | workable | Planned (milestone 2) |  |
| Workday | ATS | planned |  | Requires a per-employer account: likely BLOCKED | Public job search JSON per tenant; milestone 2. |
| iCIMS, Jobvite, BambooHR, Rippling, Pinpoint, Recruitee, Breezy HR, Teamtailor, Oracle Recruiting, SAP SuccessFactors, ADP | ATS | planned |  | Milestone 3 | Each needs its own adapter; several require candidate accounts. |
