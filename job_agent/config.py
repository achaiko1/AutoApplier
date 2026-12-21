"""Typed configuration, persisted as YAML in the data directory.

Two documents are kept:
  * settings.yaml          - search, geography, scheduling, sources, limits
  * candidate_profile.yaml - candidate facts and confirmed answers

Both are seeded from config/*.yaml templates on first run and can be edited
from the dashboard or by hand. Nothing user-specific is hardcoded in code.
"""
from __future__ import annotations

import logging
import os
import shutil
import threading
from pathlib import Path
from typing import Any, Literal, Optional

import yaml
from pydantic import BaseModel, Field

log = logging.getLogger("job_agent.config")

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_DIR = REPO_ROOT / "config"


def data_dir() -> Path:
    d = Path(os.environ.get("JOB_AGENT_DATA_DIR", REPO_ROOT / "data")).resolve()
    d.mkdir(parents=True, exist_ok=True)
    for sub in ("resumes", "screenshots", "exports", "logs"):
        (d / sub).mkdir(exist_ok=True)
    return d


def load_dotenv(path: Path | None = None) -> None:
    """Minimal .env loader (no dependency). Existing env vars win."""
    path = path or REPO_ROOT / ".env"
    if not path.exists():
        return
    raw = path.read_bytes()
    # Notepad and PowerShell can save as UTF-16 or with a byte-order mark; both hid the first key before
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
    else:
        text = raw.decode("utf-8-sig", errors="replace")
    for line in text.splitlines():
        line = line.strip().lstrip("\ufeff")
        if line.lower().startswith("export "):
            line = line[7:]
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if v and not os.environ.get(k):  # an empty variable in the environment shouldn't hide the file's value
            os.environ[k] = v


# ---------------------------------------------------------------- settings
class Region(BaseModel):
    """A geographic area. kind=polygon uses `coordinates` [[lat, lon], ...];
    kind=circle uses `center` [lat, lon] and `radius_km`."""

    id: str
    name: str
    kind: Literal["polygon", "circle"] = "polygon"
    coordinates: list[list[float]] = Field(default_factory=list)
    center: Optional[list[float]] = None
    radius_km: float = 0.0
    priority: int = 1  # 1 = best
    mode: Literal["include", "exclude"] = "include"
    enabled: bool = True
    bonus: float = 0.0  # extra geography points inside this region (e.g. Manhattan)
    rank: Optional[int] = None  # finer order inside the queue (1 = apply first); default priority * 10


class RemotePolicy(BaseModel):
    enabled: bool = True
    priority: int = 3
    accept_us_wide: bool = True
    accepted_states: list[str] = Field(default_factory=lambda: ["NY", "NJ"])
    reject_non_us_only: bool = True
    rank: Optional[int] = None  # place in the area order (see Region.rank)


class LocationSettings(BaseModel):
    regions: list[Region] = Field(default_factory=list)
    remote: RemotePolicy = Field(default_factory=RemotePolicy)
    accept_onsite: bool = True
    accept_hybrid: bool = True
    # points awarded per priority level (priority -> points out of geography weight)
    priority_points: dict[int, float] = Field(
        default_factory=lambda: {1: 1.0, 2: 0.8, 3: 0.65, 4: 0.5, 5: 0.35}
    )
    geocode_online: bool = True  # fall back to OpenStreetMap Nominatim, cached


class VerificationSettings(BaseModel):
    """Human-verification checks (CAPTCHAs): never solved by the agent. These control how they are
    detected, retried and handed to the candidate."""
    wait_after_submit_seconds: float = 15  # let an invisible check clear before calling it blocked
    retry_after_hours: float = 6  # risk-based checks often don't come back on a later try
    max_tries: int = 2  # a check that shows twice on a form nearly always shows again
    # a job on a site that often shows checks moves to another of the same employer's forms when it has one
    # (an older Greenhouse board, a Workday site, another listing's link); the check itself is never touched
    reroute: bool = True
    per_ats_concurrent: int = 2  # bursts on one ATS make checks more likely
    # sites that rarely show checks and host each company separately can take more browsers
    per_ats_overrides: dict[str, int] = Field(default_factory=lambda: {"greenhouse": 4, "workday": 8,
                                                                       "ashby": 1, "lever": 1})


class TitleSettings(BaseModel):
    families: dict[str, list[str]] = Field(default_factory=dict)
    exclude_keywords: list[str] = Field(default_factory=list)
    extra_include_patterns: list[str] = Field(default_factory=list)


class SenioritySettings(BaseModel):
    max_required_years: int = 3  # hard gate: postings requiring more are excluded
    soft_penalty_years: int = 2  # postings requiring >= this get partial seniority points
    allow_level_ii: bool = True
    include_internships: bool = False  # only internships that accept graduates
    include_contract: bool = True
    exclude_clearance_required: bool = True


class ScoringWeights(BaseModel):
    geography: float = 35
    role_fit: float = 30
    seniority: float = 20
    recency: float = 15


class FreshnessSettings(BaseModel):
    tiers_hours: list[int] = Field(default_factory=lambda: [24, 168, 720])  # today, this week, this month
    max_age_days: int = 365
    process_older: bool = True  # older postings are not rejected, just ranked after fresher ones
    process_unknown_date: bool = True


class SourceToggle(BaseModel):
    enabled: bool = True
    options: dict[str, Any] = Field(default_factory=dict)


class RateLimits(BaseModel):
    per_host_min_seconds: float = 45.0  # between submissions on the same ATS host
    parallel_workers: int = 4  # browsers applying at once, each to a different company
    per_company_daily: int = 0  # applications per company per day (0 = no limit; the user's choice 2026-12-12)
    adaptive_workers: bool = False  # True: test 4, 8 and 16 browsers an hour each, keep the one that sends most
    per_company_total: int = 0  # applications per company ever (0 = no lifetime limit; the same role is never repeated)
    company_cooldown_after: int = 5  # this many sends to one company within company_cooldown_days ...
    company_cooldown_days: int = 7  # ... rests that company until the window clears (0 = off; the user's rule 2026-12-12)
    discovery_requests_per_second: float = 4.0
    # each browser spends at least this long per application, start to start (the user asked for a moderate
    # pace, 2026-12-13). 16 browsers at 2 minutes is at most 480 applications an hour. 0 = no minimum
    min_minutes_per_application: float = 2.0


class LearningSettings(BaseModel):
    """The local model learns from Claude's answers and from comparing itself with Claude
    (job_agent/inference/learning.py)."""
    enabled: bool = True
    few_shot: int = 3  # similar earlier answers shown to the local model as examples (0 = none)
    shadow_local: bool = True  # when Claude makes a call the GPU could make, the GPU makes it too and they are compared
    shadow_cloud_rate: float = 0.05  # share of local answers spot-checked against Claude (uses a little of the plan)
    auto_route: bool = True  # move tasks to/from the GPU by measured agreement
    min_samples: int = 50  # comparisons needed before a task moves
    window: int = 100  # agreement is measured over the most recent comparisons
    promote_at: float = 0.90
    demote_at: float = 0.80


class LocalLlmSettings(BaseModel):
    """Local inference on this PC's GPU through Ollama (gpt-oss:20b by default).

    Each task named in ``tasks`` runs on the local model first; on any failure (Ollama down, timeout,
    prompt too long for num_ctx, output that fails schema checks, a busy queue) it falls back to the
    cloud backend above when ``fallback_to_cloud`` is on. Set ``enabled: false`` to go back to cloud only.
    """
    enabled: bool = True
    endpoint: str = "http://127.0.0.1:11434"  # loopback only unless allow_remote_endpoint
    allow_remote_endpoint: bool = False
    autostart: bool = True  # start `ollama serve` when the local server is down (loopback only)
    model: str = "gpt-oss:20b"
    num_ctx: int = 8192
    # 8192: llm-bench on the RTX 5080 (2026-12-13) showed +70 MB VRAM over 4096 (14.4 of 16 GB peak), and every
    # resume-match prompt overflowed 4096. Every request uses the same value: a different num_ctx makes Ollama reload the model.
    think: str = "low"  # gpt-oss reasoning effort: low | medium | high
    temperature: float = 0.2
    keep_alive: str = "30m"  # how long Ollama keeps the model in VRAM after the last request
    timeout_seconds: float = 60.0
    # tasks tried on the local model first. Free-text answers (generate, cover_letter) are checked against the
    # candidate's facts and go to Claude if they name anything the facts don't have. tailor (up to 6k output
    # tokens) and insights (large prompt) don't fit the context, so they stay on Claude.
    # all tasks: fit_check, deep_match, classify, choose, legal, generate, cover_letter, tailor, insights
    # Judgment calls stay on Claude: in llm-bench (2026-12-13, 10 jobs) the local model made the same apply
    # decision as Claude on 6 of 10 (fit_check) and scored resume matches 18 points higher on average
    # (deep_match), with low or medium reasoning alike.
    # Written answers and cover letters go to Claude: on 2026-12-13 the local model typed "None" into a required
    # question, gave a one-line answer to an open question and answered a yes/no question with a city.
    # Nothing that is submitted runs locally (see inference/router.py NEVER_LOCAL); the local model is limited to
    # job screening tasks the person turns on here.
    # The local model does the tedious screening work: is a job entry level and a fit (fit_check), how well the
    # resume matches it (deep_match, used to sort the queue) and the hourly insights summary. Claude spot-checks
    # a sample (learning.shadow_cloud_rate) and a task that drifts from Claude moves back to it automatically.
    tasks: list[str] = Field(default_factory=lambda: ["fit_check", "deep_match", "insights"])
    # off: the local model never writes or picks anything that is submitted (only for tests and benchmarks)
    allow_submitted_tasks: bool = False
    # when every cloud plan is out of usage, these tasks may use the local model instead of pausing
    when_cloud_limited: list[str] = Field(default_factory=list)
    fallback_to_cloud: bool = True
    # GPU scheduling: one request at a time to start with; raise only after llm-bench shows a gain
    # (Ollama's OLLAMA_NUM_PARALLEL must be at least this value)
    concurrency: int = 1
    max_queue: int = 32  # beyond this, low-priority requests go to the cloud (or skip) instead of waiting
    queue_wait_seconds: float = 90.0  # a request that waits longer than this gives up its place
    # lower runs first: a browser waiting on a form answer beats background scoring
    priorities: dict[str, int] = Field(default_factory=lambda: {
        "classify": 0, "choose": 0, "legal": 0, "generate": 1, "fit_check": 2, "cover_letter": 3,
        "tailor": 3, "deep_match": 5, "insights": 8})
    cache: bool = True  # identical prompts (same job, same question, same profile) reuse the earlier answer
    cache_days: int = 14
    learning: LearningSettings = Field(default_factory=LearningSettings)
    chars_per_token: float = 3.2  # conservative estimate used to keep prompts inside num_ctx
    reasoning_reserve_tokens: int = 512  # room left for gpt-oss's reasoning before the answer


class LlmSettings(BaseModel):
    """Which Claude backend writes free text (tailoring, cover letters, open questions).

    none        - no AI at all: rule-based tailoring, grounded template cover letters,
                  unknown questions go to the exception queue. Costs nothing.
    claude_code - the Claude Code CLI on this computer, signed in with the user's own
                  Claude subscription. No API billing; when the plan's usage limit is hit
                  the agent waits for the reset (or falls back, see on_limit).
    api         - Anthropic API key, billed per token, hard-capped by api_budget.
    """
    backend: Literal["none", "claude_code", "api"] = "claude_code"
    api_model: str = "claude-haiku-5-5"  # cheapest current model; tailoring output is validated anyway
    cli_model: str = "haiku"  # alias passed to `claude --model`; small model stretches subscription limits
    cli_path: str = "claude"
    cli_timeout_seconds: int = 180
    on_limit: Literal["wait", "fallback"] = "wait"  # wait: pause applications until the limit resets
    # when Claude's plan limit is hit, keep going with OpenAI's Codex CLI signed in with a ChatGPT plan
    fallback: Literal["none", "codex"] = "codex"
    codex_path: str = "codex"
    codex_model: str = ""  # empty: the Codex CLI's default model for the signed-in plan
    default_wait_minutes: int = 60  # when the reset time can't be read from the CLI message
    local: LocalLlmSettings = Field(default_factory=LocalLlmSettings)


class ApiBudget(BaseModel):
    anthropic_daily_usd: float = 1.0
    anthropic_monthly_usd: float = 15.0
    serpapi_daily_searches: int = 40  # used when the account's remaining searches can't be read
    serpapi_auto: bool = True  # spread the account's remaining monthly searches evenly over the days left
    max_llm_calls_per_application: int = 60


class MatchSettings(BaseModel):
    enabled: bool = True
    # Phases: apply to every available 90+ match first, then 80+, then 75+ ... A refresh that finds new 90+
    # roles puts them back at the front. min_apply is the floor: nothing below it is ever sent.
    tiers: list[float] = Field(default_factory=lambda: [90, 80, 75, 70, 65, 60, 55, 50, 45, 40, 35, 30])
    min_apply: float = 30  # below 50 the rubric means a different specialty or clearly too senior
    quick_min_for_deep: float = 40  # below this quick score, a job isn't worth a Claude read
    per_cycle: int = 25  # Claude match reads per scan cycle
    fallback_quick_min: float = 70  # without Claude: quick score needed to apply


class OncallSettings(BaseModel):
    """The on-call agent: checks for blockages every few minutes, fixes what it can on the spot, and when a
    problem survives that, has Claude Code find the cause and write a fix that ships through CI and the
    self-update (tests must pass; a fix that does not clear the problem is reverted automatically)."""
    enabled: bool = True  # detection and on-the-spot fixes every check_minutes
    check_minutes: int = 5
    idle_minutes: int = 15  # browsers with nothing started for this long while jobs are ready = blockage
    auto_fix: bool = True  # hand a blockage that survives the on-the-spot fixes to Claude Code for a code fix
    auto_ship: bool = True  # push a fix that passed every check so CI merges it and the updater installs it
    model: str = "opus"  # `claude --model` for diagnosis and fixes
    fix_timeout_minutes: int = 40
    max_fixes_per_day: int = 8  # D: the on-call agent must keep things moving (2026-12-16)
    max_tries_per_problem: int = 2
    max_changed_lines: int = 300
    max_changed_files: int = 8
    require_failing_test: bool = True  # the fix must add a test that fails on the old code
    probation_minutes: int = 60  # a shipped fix is watched this long; the same blockage again = revert
    ship_wait_minutes: int = 45  # how long to wait for CI to merge a pushed fix
    # the report: the diagnose checks every report_every_minutes, as a dashboard card and a notification when
    # something is wrong (0 = no reports)
    report_every_minutes: int = 120
    report_ai: bool = True  # Claude reads each report for problems the fixed checks don't know
    report_model: str = "sonnet"
    notify_url: str = ""  # optional phone push: an ntfy topic URL you own, e.g. https://ntfy.sh/<long-random-name>
    notify_every_report: bool = False  # false: notify only when things get worse, a new problem appears or it recovers
    # version checkpoints: each installed version's success rate, sends/hour, errors (and CAPTCHAs, shown only)
    checkpoint_every_minutes: int = 180
    rollback_enabled: bool = True  # put the code back to the last version that applied clearly better
    rollback_min_tries: int = 40  # live tries each version needs before it is compared
    rollback_min_hours: float = 3
    max_rollbacks_per_day: int = 1


class Settings(BaseModel):
    oncall: OncallSettings = Field(default_factory=OncallSettings)
    verification: VerificationSettings = Field(default_factory=VerificationSettings)
    # most applications a day that are handed to the candidate (questions, bot checks, personal submit);
    # the rest wait, best first, for the next day. 0 = no limit
    attention_daily_max: int = 0  # a goal for later, off for now (user, 2026-12-11)
    daily_limit: int = 0  # 0 = no daily cap: keep applying, pausing only while AI usage limits reset
    scan_interval_minutes: int = 30
    live_mode: bool = False  # dry-run by default
    # assisted: AI writing per llm.backend, switched off per job when an employer restricts AI content.
    # deterministic: never use an LLM for content; answers come only from candidate data and fixed rules.
    application_mode: Literal["assisted", "deterministic"] = "assisted"
    workday_review_first: int = 0  # set N>0 to have the first N Workday applications wait at Review for you to submit
    match: MatchSettings = Field(default_factory=MatchSettings)
    fit_check: bool = True  # before applying, Claude checks the role is entry-level and fits the resume
    tailor_resume: bool = True  # role-specific resume PDF per application (truthful reordering/rewording)
    auto_submit_threshold: float = 70
    max_attempts: int = 2
    concurrency: int = 1
    weights: ScoringWeights = Field(default_factory=ScoringWeights)
    freshness: FreshnessSettings = Field(default_factory=FreshnessSettings)
    seniority: SenioritySettings = Field(default_factory=SenioritySettings)
    titles: TitleSettings = Field(default_factory=TitleSettings)
    location: LocationSettings = Field(default_factory=LocationSettings)
    sources: dict[str, SourceToggle] = Field(default_factory=dict)
    rate_limits: RateLimits = Field(default_factory=RateLimits)
    api_budget: ApiBudget = Field(default_factory=ApiBudget)
    llm: LlmSettings = Field(default_factory=LlmSettings)
    timezone: str = "America/New_York"
    sheets_spreadsheet_name: str = "SWE Application Tracker"


# ---------------------------------------------------------------- profile
class Education(BaseModel):
    school: str = ""
    degree: str = ""
    field: str = ""
    start: str = ""
    graduation: str = ""  # e.g. 2026-05
    gpa: Optional[str] = None  # only if candidate chose to share
    honors: str = ""


class Experience(BaseModel):
    company: str = ""
    title: str = ""
    start: str = ""
    end: str = ""
    location: str = ""
    bullets: list[str] = Field(default_factory=list)


class ResumeVersion(BaseModel):
    id: str
    filename: str
    label: str = "default"
    uploaded_at: str = ""
    default: bool = False


class Profile(BaseModel):
    first_name: str = ""
    last_name: str = ""
    preferred_name: str = ""
    email: str = ""
    phone: str = ""
    city: str = ""
    state: str = ""
    county: str = ""  # some Workday sites require it
    country: str = "United States"
    postal_code: str = ""
    street_address: str = ""  # only used when a form requires a street address
    linkedin: str = ""
    github: str = ""
    website: str = ""
    pronouns: str = ""

    # confirmed legal / eligibility facts (None = not confirmed -> review)
    us_citizen: Optional[bool] = None
    authorized_us: Optional[bool] = None
    sponsorship_now: Optional[bool] = None
    sponsorship_future: Optional[bool] = None
    willing_to_relocate_nyc: Optional[bool] = None
    open_to_onsite: Optional[bool] = None
    open_to_hybrid: Optional[bool] = None
    open_to_remote: Optional[bool] = None
    over_18: Optional[bool] = None
    security_clearance: Optional[str] = None  # never inferred
    # every citizenship the candidate holds, as confirmed by them (e.g. ["United States", "Russia"])
    citizenships: list[str] = Field(default_factory=list)
    # the candidate's own figure for current/previous pay questions ("0" for a new grad not employed); never inferred
    current_salary: Optional[str] = None
    salary_expectation: Optional[str] = None  # None -> leave optional blank / review
    salary_number: Optional[str] = None  # used only when a form insists on a number and the posting gives none
    interview_recording_ok: Optional[bool] = None
    legal_name_confirmed: Optional[bool] = None  # the profile name is the full legal name
    high_school_rank: Optional[str] = None  # e.g. "top 10%"
    earliest_start_date: Optional[str] = None
    notice_period: Optional[str] = None
    professional_experience_years: Optional[float] = None  # confirmed; used for 'at least N years?' knockouts

    # disclosures must be confirmed individually; key -> {"answer": bool|str, "confirmed": bool}
    disclosures: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # companies the candidate has previously worked for (exact names)
    previous_employers: list[str] = Field(default_factory=list)
    # EEO preference: "decline" or a dict of explicit answers
    eeo_policy: str = "decline"
    eeo_answers: dict[str, Any] = Field(default_factory=dict)
    how_did_you_hear_default: str = "Company website"

    education: list[Education] = Field(default_factory=list)
    experience: list[Experience] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list)  # spoken languages, e.g. [English (Native)]
    high_school: Optional[str] = None
    # anything else true about the candidate that applications ask (test scores, interests, strengths):
    # given to the AI as facts, kept only on this computer
    about_me: str = ""
    # what the candidate is adding to the next resume (e.g. a new project): used only to pre-score matches until
    # the new resume is uploaded, never in application text or tailoring
    pending_resume_additions: str = ""
    # the candidate's own stories (true events, in their words) and sample answers that set the writing voice;
    # kept in data/voice.yaml (never committed) and merged in on load
    stories: list[str] = Field(default_factory=list)
    voice_samples: list[str] = Field(default_factory=list)
    actively_interviewing: Optional[bool] = None
    preferred_work_locations: list[str] = Field(default_factory=list)  # for 'which offices?' questions
    projects: list[dict[str, Any]] = Field(default_factory=list)
    summary: str = ""
    resume_text: str = ""
    resumes: list[ResumeVersion] = Field(default_factory=list)

    # reusable answers to recurring questions: normalized question -> answer
    saved_answers: dict[str, str] = Field(default_factory=dict)
    cover_letter_policy: Literal["llm", "template", "never"] = "llm"
    cover_letter_template: str = ""

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    def default_resume(self) -> Optional[ResumeVersion]:
        for r in self.resumes:
            if r.default:
                return r
        return self.resumes[0] if self.resumes else None


# ---------------------------------------------------------------- store
class ConfigStore:
    """Loads and saves settings/profile YAML with a lock (dashboard + worker share it)."""

    def __init__(self, root: Path | None = None):
        self.root = root or data_dir()
        self._lock = threading.RLock()
        self.settings_path = self.root / "settings.yaml"
        self.profile_path = self.root / "candidate_profile.yaml"
        self.companies_path = self.root / "companies.yaml"
        for path, tmpl in (
            (self.settings_path, "settings.default.yaml"),
            (self.profile_path, "candidate_profile.template.yaml"),
            (self.companies_path, "companies.yaml"),
        ):
            if not path.exists() and (TEMPLATE_DIR / tmpl).exists():
                shutil.copy(TEMPLATE_DIR / tmpl, path)

    @staticmethod
    def _read(path: Path) -> dict:
        if not path.exists():
            return {}
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}

    @staticmethod
    def _write(path: Path, data: dict) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
        tmp.replace(path)

    def settings(self) -> Settings:
        with self._lock:
            return Settings.model_validate(self._read(self.settings_path))

    def save_settings(self, s: Settings) -> None:
        with self._lock:
            self._write(self.settings_path, s.model_dump(mode="json"))

    def profile(self) -> Profile:
        with self._lock:
            data = self._read(self.profile_path)
            voice = self.profile_path.parent / "voice.yaml"  # stories and writing samples, edited by hand
            if voice.exists():
                try:
                    v = yaml.safe_load(voice.read_text(encoding="utf-8")) or {}
                    for k in ("stories", "voice_samples"):
                        if isinstance(v.get(k), list):
                            data[k] = [str(x).strip() for x in v[k] if str(x).strip()]
                except Exception as e:
                    log.warning("data/voice.yaml could not be read: %s", e)
            return Profile.model_validate(data)

    def save_profile(self, p: Profile) -> None:
        with self._lock:
            self._write(self.profile_path, p.model_dump(mode="json"))

    def companies(self) -> dict[str, list[dict]]:
        """ATS company registry: {"greenhouse": [{"slug":..., "name":...}], ...}"""
        with self._lock:
            data = self._read(self.companies_path)
            # boards that ship in a later version are added once, without undoing the user's edits
            shipped = self._read(TEMPLATE_DIR / "companies.yaml")
            merged = set(data.get("_merged_boards") or [])
            added = False
            for ats, boards in shipped.items():
                if ats.startswith("_") or not isinstance(boards, list):
                    continue
                have = {str(b.get("slug", "")).lower() for b in data.get(ats) or []}
                for b in boards:
                    key = f"{ats}:{str(b.get('slug', '')).lower()}"
                    if key in merged:
                        continue
                    merged.add(key)
                    added = True
                    if str(b.get("slug", "")).lower() not in have:
                        data.setdefault(ats, []).append(b)
            if added:
                data["_merged_boards"] = sorted(merged)
                self._write(self.companies_path, data)
            out = {k: v for k, v in data.items() if not k.startswith("_")}
            for boards in out.values():  # a numeric slug (e.g. 8451) reads from YAML as a number
                for b in boards if isinstance(boards, list) else []:
                    if isinstance(b, dict):
                        for f in ("slug", "name"):
                            if f in b and not isinstance(b[f], str):
                                b[f] = str(b[f])
            return out

    def save_companies(self, data: dict) -> None:
        with self._lock:
            keep = {k: v for k, v in self._read(self.companies_path).items() if k.startswith("_")}
            self._write(self.companies_path, {**data, **keep})

    def add_company(self, ats: str, slug: str, name: str = "", note: str = "") -> bool:
        with self._lock:
            data = self.companies()
            lst = data.setdefault(ats, [])
            if any(c.get("slug", "").lower() == slug.lower() for c in lst):
                return False
            entry = {"slug": slug, "name": name or slug}
            if note:
                entry["note"] = note
            lst.append(entry)
            self.save_companies(data)
            return True
