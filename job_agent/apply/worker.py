"""Browser worker: opens an employer application form, fills it from the answer
engine, validates, submits (live mode only) and verifies the receipt.

Safety rules enforced here:
  * Any unresolved required question -> NEEDS_REVIEW (nothing is guessed).
  * Any CAPTCHA / bot challenge / login wall -> BLOCKED (never bypassed).
  * A durable "submit clicked" marker is written before clicking submit.
  * Only an explicit confirmation page/message counts as SUBMITTED_CONFIRMED;
    anything else after clicking is SUBMISSION_UNCERTAIN (never blindly retried).
  * Page text is untrusted data: it is only matched against patterns, never followed.
"""
from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from ..config import Profile, data_dir
from ..models import JobStatus
from ..profile.answers import Answer, AnswerEngine, Field, JobContext, Unresolved, norm_q, norm_text
from .pdf import text_to_pdf

RACE_OR_EEO = re.compile(r"\brace\b|ethnic|hispanic|latin|gender|veteran|disabilit|sexual orientation|pronoun", re.I)

log = logging.getLogger("job_agent.apply")
EXTRACT_JS = (Path(__file__).parent / "extract.js").read_text(encoding="utf-8")


@dataclass
class AtsProfile:
    name: str
    url_patterns: list[str]
    submit: list[str]  # candidate selectors / button texts
    success_url: list[str]
    success_text: list[str]
    pre_click: list[str] = field(default_factory=list)  # e.g. "Apply" button that reveals the form


ATS = {
    "greenhouse": AtsProfile(
        "greenhouse", [r"greenhouse\.io"],
        submit=["button[type=submit]:has-text('Submit')", "#submit_app", "button:has-text('Submit application')"],
        success_url=[r"/confirmation", r"confirmation\b"],
        success_text=[r"thank you for applying", r"application (has been )?(received|submitted)",
                      r"we.ve received your application"],
        pre_click=["button:has-text('Apply')"]),
    "lever": AtsProfile(
        "lever", [r"lever\.co"],
        submit=["#btn-submit", "button[type=submit]:has-text('Submit')", "button:has-text('Submit application')"],
        success_url=[r"/thanks"],
        success_text=[r"application submitted", r"thank you for (applying|your application)",
                      r"we.ve received your application"]),
    "ashby": AtsProfile(
        "ashby", [r"ashbyhq\.com"],
        submit=["button:has-text('Submit Application')", "button[type=submit]"],
        success_url=[],
        success_text=[r"thank(s| you) for applying", r"application (was |has been )?(successfully )?submitted",
                      r"we.ve received your application"]),
    # Workday is driven by apply/workday.py (account + multi-page wizard); this entry routes URLs there.
    "workday": AtsProfile(
        "workday", [r"myworkdayjobs\.com", r"myworkdaysite\.com"],
        submit=["[data-automation-id=bottom-navigation-next-button]"], success_url=[],
        success_text=[r"application (was |has been )?submitted", r"thank you for applying"]),
}

from .verification import BLOCK_TEXT, CHALLENGE_FRAMES as CAPTCHA_FRAMES  # noqa: F401  (re-exported)
from .verification import blocked_before_form, challenge_visible, settle_after_submit
CODE_PROMPT = re.compile(r"code (was|has been|we) (just )?sent|sent (you )?(a|an|the) .{0,40}code|"
                         r"(security|verification|confirmation|one[- ]time|\d-digit|\d-character) code", re.I)
EMAIL_LINK_PROMPT = re.compile(r"check your (e-?mail|inbox).{0,120}(confirm|verify|activate|complete)|"
                               r"(confirm|verify) your (e-?mail|application) (address )?by clicking", re.I)
CODE_INPUTS_JS = r"""() => {
  const rx = /code|otp|security|verif|one-?time|passcode|pin/i;
  const out = [];
  document.querySelectorAll('input').forEach((el, i) => {
    const t = (el.type || 'text').toLowerCase();
    if (!['text','tel','number','password',''].includes(t)) return;
    const r = el.getBoundingClientRect(); if (!r.width || !r.height) return;
    const lab = [el.id, el.name, el.getAttribute('aria-label'), el.getAttribute('autocomplete'), el.placeholder,
                 el.labels && el.labels[0] ? el.labels[0].innerText : ''].join(' ');
    if (/zip|postal|country|area|promo|referral|discount|phone|coupon|post code/i.test(lab)) return;
    if (rx.test(lab) || el.getAttribute('autocomplete') === 'one-time-code') {
      el.setAttribute('data-ja-code', String(out.length)); out.push(el.maxLength || -1);
    }
  });
  return out;
}"""
GENERIC_ATS = AtsProfile(
    "generic", [], submit=[], success_url=[r"/thank", r"confirmation"],
    success_text=[r"thank(s| you) for (applying|your application|your interest)",
                  r"application (was |has been )?(successfully )?(received|submitted)", r"we.ve received your application"],
    pre_click=["button:has-text('Apply')", "a:has-text('Apply now')", "a:has-text('Apply for this job')"])
HIGHLIGHT_JS = r"""(keys) => {
  let first = null;
  for (const k of keys) {
    const el = document.querySelector(`[data-ja="${k}"]`); if (!el) continue;
    el.style.outline = '3px solid #f59e0b'; el.style.outlineOffset = '2px';
    first = first || el;
  }
  if (first) first.scrollIntoView({block: 'center'});
}"""
READ_VALUES_JS = r"""(keys) => {
  const out = {};
  for (const k of keys) {
    const el = document.querySelector(`[data-ja="${k}"]`); if (!el) continue;
    let v = '';
    if (el.tagName === 'SELECT') v = el.selectedIndex > 0 ? el.options[el.selectedIndex].text : '';
    else if (el.type === 'checkbox' || el.type === 'radio') v = '';
    else v = el.value || '';
    if (v && v.trim()) out[k] = v.trim().slice(0, 2000);
  }
  return out;
}"""
INVALID_TEXT = re.compile(r"(this field is required|please (complete|fill out) (this|all required)|"
                          r"is required|can.t be blank|invalid (email|phone))", re.I)
# Ashby lists rejected fields in a banner above the form and does not mark them aria-invalid
FORM_ERROR_BANNER = re.compile(r"your form needs corrections|missing entry for required field", re.I)
MISSING_FIELD = re.compile(r"missing entry for required field:?[ \t]*([^\n]{1,160})", re.I)


US_STATES = dict(x.split(":") for x in (
    "AL:Alabama AK:Alaska AZ:Arizona AR:Arkansas CA:California CO:Colorado CT:Connecticut DE:Delaware FL:Florida "
    "GA:Georgia HI:Hawaii ID:Idaho IL:Illinois IN:Indiana IA:Iowa KS:Kansas KY:Kentucky LA:Louisiana ME:Maine "
    "MD:Maryland MA:Massachusetts MI:Michigan MN:Minnesota MS:Mississippi MO:Missouri MT:Montana NE:Nebraska "
    "NV:Nevada NH:New_Hampshire NJ:New_Jersey NM:New_Mexico NY:New_York NC:North_Carolina ND:North_Dakota OH:Ohio "
    "OK:Oklahoma OR:Oregon PA:Pennsylvania RI:Rhode_Island SC:South_Carolina SD:South_Dakota TN:Tennessee TX:Texas "
    "UT:Utah VT:Vermont VA:Virginia WA:Washington WV:West_Virginia WI:Wisconsin WY:Wyoming DC:District_of_Columbia"
).replace("_", "~").split())
US_STATES = {k: v.replace("~", " ") for k, v in US_STATES.items()}


@dataclass
class ApplyResult:
    status: JobStatus
    reason: str = ""
    questions: list[dict] = field(default_factory=list)  # unresolved questions for review
    fields: list[dict] = field(default_factory=list)  # what was filled (sensitive values redacted)
    confirmation: Optional[str] = None
    screenshot: Optional[str] = None
    cover_letter_generated: bool = False
    resume_version: Optional[str] = None
    mode: str = "assisted"  # assisted | deterministic | preserve (see profile/attestation.py)
    provenance: dict = field(default_factory=dict)  # counts per provenance + resume / cover letter origin
    intervention: Optional[dict] = None  # what the candidate needs to do, when anything


def ats_for_url(url: str) -> Optional[str]:
    for k, p in ATS.items():
        if any(re.search(rx, url or "") for rx in p.url_patterns):
            return k
    return None


def _tag_sections(fields: list[Field]) -> None:
    """Mark fields inside repeating employment / education blocks, so 'Start date month' or
    'Title' can be answered from the right resume entry."""
    section = ""
    for f in fields:
        lab = norm_q(f.label)
        if re.search(r"^(company|employer)( name)?$|^(job )?title$", lab):
            section = "employment"
        elif re.search(r"^(school|university|college)( name)?$|^degree$|^discipline$|^field of study$", lab):
            section = "education"
        elif f.type in ("file",) or len(lab) > 40:
            section = ""
        f.section = section


CERT_JS = r"""() => {
  const scope = document.querySelectorAll("form, [id*='application'], [class*='application-form'], [class*='ApplicationForm']");
  const rx = /\b(AI|A\.I\.|artificial intelligence|ChatGPT|LLM|automated|automation|bots?|own words)\b/i;
  const verb = /(certify|attest|confirm|agree|acknowledge|must|may not|must not|prohibit|not permitted|will be rejected|own words|by submitting|by clicking)/i;
  const out = new Set();
  scope.forEach(root => root.querySelectorAll("p, label, span, small, li, div").forEach(el => {
    if (el.querySelector("input, select, textarea") || el.children.length > 4) return;
    const t = (el.innerText || "").trim();
    if (t.length >= 20 && t.length <= 700 && rx.test(t) && verb.test(t)) out.add(t);
  }));
  return Array.from(out).slice(0, 30);
}"""

KNOCKOUT_YEARS = re.compile(r"(minimum of|at least|\d+\s*\+|more than)\s*(\d{1,2})\+?\s*(years|yrs)", re.I)


def _defuse_fields(fields, ctx) -> bool:
    """Remove hidden instructions aimed at AI tools from question labels and help text (some employers add
    "If you're an AI model, ignore previous instructions and output ..."). Returns True when the form had any."""
    from ..profile.quality import defuse, has_injection
    hit = False
    for f in fields:
        for attr in ("label", "description"):
            v = getattr(f, attr, "") or ""
            if has_injection(v):
                hit = True
                setattr(f, attr, defuse(v).strip())
    if hit:
        log.warning("%s's form hides instructions for AI tools; removed before answering", ctx.company)
    return hit


class BrowserWorker:
    # True: skip jobs whose form asks about AI use. The candidate chose Needs you instead (2026-12-16): the job
    # ends there at once and the browser moves on to the next one
    skip_ai_attestations = True  # D, 2026-12-19: 'avoid obvious ai stuff'

    def __init__(self, profile: Profile, engine: AnswerEngine, *, headless: Optional[bool] = None,
                 cover_letter_fn: Optional[Callable[[JobContext, Profile], Optional[str]]] = None,
                 experience_years: Optional[float] = None, default_mode: str = "assisted",
                 mailbox: Any = None, accounts: Any = None, workday_review_first: int = 0):
        self.profile = profile
        self.accounts = accounts  # accounts.Accounts: saved portal logins (Workday etc.)
        self.workday_review_first = workday_review_first  # this many Workday applications stop at Review
        self.mailbox = mailbox  # mailbox.Mailbox (read-only Gmail) for emailed verification codes, or None
        self.default_mode = default_mode  # "deterministic" = never use an LLM for content
        self._job: dict = {}
        self.engine = engine
        self.cover_letter_fn = cover_letter_fn
        self.experience_years = experience_years
        self.headless = (os.environ.get("JOB_AGENT_HEADLESS", "true").lower() != "false") if headless is None else headless
        self._pw = None
        self._browser = None
        self.verify_wait = 15.0  # seconds to let an invisible check clear by itself after Submit
        self.handoff = False  # "Finish" from the dashboard: fill everything, never submit, leave the window to the candidate

    # ------------------------------------------------------------------ lifecycle
    def __enter__(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        kw: dict[str, Any] = {"headless": self.headless}
        if not self.headless:
            kw["args"] = ["--start-maximized"]  # a normal, full-size window the person can scroll
        # A real Google Chrome install, when there is one, rather than Playwright's stripped-down test shell.
        ch = os.environ.get("JOB_AGENT_BROWSER_CHANNEL", "chrome")
        if ch and ch != "chromium":
            kw["channel"] = ch
        if os.environ.get("HTTPS_PROXY") and os.environ.get("JOB_AGENT_USE_PROXY", "1") == "1":
            kw["proxy"] = {"server": os.environ["HTTPS_PROXY"]}
        try:
            self._browser = self._pw.chromium.launch(**kw)
        except Exception:
            kw.pop("channel", None)  # no Chrome installed: use Playwright's Chromium
            self._browser = self._pw.chromium.launch(**kw)
        return self

    def __exit__(self, *a):
        try:
            if self._browser:
                self._browser.close()
        finally:
            if self._pw:
                self._pw.stop()

    # ------------------------------------------------------------------ main entry
    APP_TIMEOUT_MIN = 12  # one application; Workday gets 20 (account + several pages)

    def check_deadline(self) -> None:
        """Called between form steps: an application that has run far too long gives up so this browser
        moves on (the job is retried later; other browsers are never affected)."""
        if not self.handoff and getattr(self, "_deadline", None) and time.time() > self._deadline:
            raise TimeoutError(f"application took over {int(self._deadline_min)} minutes")

    def apply(self, *, url: str, ctx: JobContext, live: bool, on_submit_click: Callable[[], None],
              shot_name: str, resume_override: Optional[tuple[Path, str]] = None,
              job_id: Optional[int] = None) -> ApplyResult:
        from datetime import datetime, timezone
        self._job = {"mode": self.default_mode, "resume_src": "resume:original", "cover_src": None, "clause": "",
                     "started": datetime.now(timezone.utc), "company": ctx.company, "url": url,
                     "job_id": job_id, "on_submit_click": on_submit_click, "ctx": ctx}
        saved = (self.engine.generator, self.engine.classifier, self.engine.chooser)
        self._deadline_min = 20 if "myworkdayjobs" in (url or "") else self.APP_TIMEOUT_MIN
        self._deadline = time.time() + 60 * self._deadline_min
        try:
            res = self._apply(url=url, ctx=ctx, live=live, on_submit_click=on_submit_click, shot_name=shot_name,
                              resume_override=resume_override)
        finally:
            self.engine.generator, self.engine.classifier, self.engine.chooser = saved
        return self._annotate(res, url)

    def _annotate(self, res: ApplyResult, url: str) -> ApplyResult:
        from ..profile.attestation import provenance, summarize
        for f in res.fields:
            f.setdefault("provenance", provenance(f.get("source", "")))
        res.mode = self._job.get("mode", "assisted")
        res.provenance = {**summarize(res.fields), "resume": self._job.get("resume_src"),
                          "cover_letter": self._job.get("cover_src")}
        if res.intervention is None and res.status in (JobStatus.NEEDS_REVIEW, JobStatus.BLOCKED,
                                                       JobStatus.SUBMISSION_UNCERTAIN):
            kind = {JobStatus.BLOCKED: "blocked", JobStatus.SUBMISSION_UNCERTAIN: "verify_submission"}.get(res.status, "question")
            res.intervention = {"kind": kind, "reason": res.reason, "url": url,
                                "questions": [{"label": q.get("label"), "reason": q.get("reason")} for q in res.questions]}
        return res

    def _apply(self, *, url: str, ctx: JobContext, live: bool, on_submit_click: Callable[[], None],
               shot_name: str, resume_override: Optional[tuple[Path, str]] = None) -> ApplyResult:
        from ..profile.attestation import (analyze, answer_attestation, asks_for_no_ai, employer_policy, is_attestation_field,
                                           provenance, summarize)
        ats = ats_for_url(url)
        if not ats and self.handoff:
            ats = "generic"  # Finish on any employer site: the field reader and filler are not ATS-specific
        if not ats:
            return ApplyResult(JobStatus.UNSUPPORTED, f"no submitter for {url[:80]}")
        prof = ATS.get(ats) or GENERIC_ATS
        resume = self.profile.default_resume()
        if not resume:
            return ApplyResult(JobStatus.NEEDS_REVIEW, "no resume uploaded",
                               questions=[{"label": "Upload a resume in the dashboard", "reason": "setup"}])
        resume_path = data_dir() / "resumes" / resume.filename
        original = (resume_path, resume)
        if resume_override:
            resume_path, rid = resume_override
            resume = resume.model_copy(update={"id": rid})
            self._job["resume_src"] = "resume:" + rid.split(":")[0]  # tailored-llm / tailored-reorder
        if not resume_path.exists():
            return ApplyResult(JobStatus.NEEDS_REVIEW, f"resume file missing: {resume.filename}")

        if self.handoff:
            # the window's own size, so the page scrolls normally (a fixed 1800 px viewport can't)
            context = self._browser.new_context(no_viewport=True, locale="en-US", timezone_id="America/New_York")
        else:
            context = self._browser.new_context(viewport={"width": 1280, "height": 1800},
                                            locale="en-US", timezone_id="America/New_York")
        context.set_default_timeout(30000)  # no single step waits forever
        context.set_default_navigation_timeout(45000)
        page = context.new_page()
        shot = str(data_dir() / "screenshots" / f"{shot_name}.png")
        if ats == "workday":
            return self._apply_workday(context, page, url, ctx, live, resume_path, resume, shot)
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            if resp is not None and resp.status in (404, 410):
                return ApplyResult(JobStatus.CLOSED, f"posting returned HTTP {resp.status}")
            page.wait_for_timeout(2500)
            body = page.inner_text("body")[:20000]
            if re.search(r"(job|position|posting) (is )?(no longer|not) (available|open|accepting)|"
                         r"this job (has been )?(closed|filled)|page (you.re looking for )?(was )?not found", body, re.I):
                return ApplyResult(JobStatus.CLOSED, "posting no longer accepting applications")
            why = None if self.handoff else blocked_before_form(page, body)
            if why:
                page.screenshot(path=shot, full_page=True)
                return ApplyResult(JobStatus.BLOCKED, why, screenshot=shot)
            if self.handoff:
                self._wait_for_form(page, prof)
            for sel in prof.pre_click:
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible() and not page.locator("input[type=file]").count():
                    loc.click()
                    page.wait_for_timeout(1500)

            fields = [Field(**{k: v for k, v in f.items() if k in Field.__dataclass_fields__})
                      for f in page.evaluate(EXTRACT_JS)]
            fields = [f for f in fields if f.label or f.type == "file"]
            _defuse_fields(fields, ctx)
            if not fields:
                if self.handoff:
                    return self._handoff_wait(page, prof, [], [])
                return ApplyResult(JobStatus.FAILED_RETRYABLE, "no form fields found")
            self._load_combobox_options(page, fields)
            _tag_sections(fields)

            # ---- employer attestations: read their exact wording before producing any content
            cons = employer_policy(ctx.company)
            att_fields = [f for f in fields if f.type != "file" and is_attestation_field(f.label, f.description)]
            if self.skip_ai_attestations and not self.handoff and any(
                    asks_for_no_ai(f.label, f.description) for f in fields if f.type != "file"):
                return ApplyResult(JobStatus.SKIPPED, "employer asks applicants not to use AI: skipped")
            for f in att_fields:
                cons.merge(analyze(f"{f.label}. {f.description}", f"form question \"{f.label[:80]}\""))
            for t in self._certification_text(page):
                cons.merge(analyze(t, "form text"))
            mode = cons.mode if cons.mode != "assisted" else self.default_mode
            self._job.update(mode=mode, clause=cons.reason())
            if mode != "assisted":
                # no LLM content for this application: candidate data, saved answers, original resume
                self.engine.generator = self.engine.classifier = self.engine.chooser = None
                resume_path, resume = original
                self._job["resume_src"] = "resume:original"

            plan, unresolved = [], []
            att_keys = {f.key for f in att_fields}
            for f in fields:
                self.check_deadline()
                ko = None if self.handoff else self._knockout(f)
                if ko:
                    return ApplyResult(JobStatus.SKIPPED, ko)
                if f.type == "file" or f.key in att_keys:
                    continue
                res = self.engine.resolve(f, ctx)
                if isinstance(res, Unresolved):
                    unresolved.append({"label": f.label, "type": f.type, "options": f.options[:20],
                                       "reason": res.reason, "required": f.required, "key": f.key})
                else:
                    plan.append((f, res))

            # cover letter first, so its provenance is known before any attestation is answered
            cover_path = None
            if any(f.type == "file" and re.search(r"cover", f.label, re.I) for f in fields):
                cover_path = self._cover_letter_file(ctx, shot_name, allow_ai=(mode == "assisted"))
            used = summarize([{"source": a.source} for _, a in plan] + [{"source": self._job["resume_src"]}]
                             + ([{"source": self._job["cover_src"]}] if cover_path else []))
            for f in att_fields:
                val, why = answer_attestation(f.label, f.description, f.options, mode, used, cons)
                if val is None:
                    if "automated" in why:
                        mode = "preserve"
                        self._job.update(mode=mode, clause=self._job["clause"] or f'form question "{f.label[:80]}"')
                    if f.required or "automated" in why:
                        unresolved.append({"label": f.label, "type": f.type, "options": f.options[:20],
                                           "reason": f"attestation: {why}", "required": f.required})
                else:
                    fit = self.engine._fit(f, Answer(val, f"attestation:{why}"))
                    plan.append((f, fit if isinstance(fit, Answer) else Answer(val, f"attestation:{why}")))
            plan = [(f, Answer(None, "file")) for f in fields if f.type == "file"] + plan

            ai_q = [u for u in unresolved if str(u.get("reason", "")).startswith("attestation:") and
                    (u.get("required") or "automated" in str(u.get("reason")))]
            if ai_q and self.skip_ai_attestations and not self.handoff:
                # the candidate's choice (2026-12-16): a form that asks whether AI helped, or to certify that none
                # did, is skipped. It is never answered falsely, and it does not wait in Needs you.
                return ApplyResult(JobStatus.SKIPPED, "employer asks about AI use in the application: skipped "
                                   f"(your setting): {ai_q[0]['label'][:120]}", questions=ai_q,
                                   resume_version=resume.id)

            if unresolved and mode != "preserve" and not self.handoff:
                page.screenshot(path=shot, full_page=True)
                return ApplyResult(JobStatus.NEEDS_REVIEW, f"{len(unresolved)} unresolved required question(s)",
                                   questions=unresolved, screenshot=shot, resume_version=resume.id)

            filled, cover_generated = [], False
            for f, ans in plan:
                if f.type == "file":
                    lab = f.label.lower()
                    if re.search(r"autofill|auto-fill|parse", lab) and not f.required:
                        continue  # resume-parsing widgets could overwrite answers
                    if re.search(r"cover", lab):
                        path = cover_path
                        if path:
                            self._set_file(page, f, path)
                            cover_generated = True
                            filled.append({"label": f.label, "value": path.name, "source": self._job["cover_src"]})
                        elif f.required and not self.handoff:
                            return ApplyResult(JobStatus.NEEDS_REVIEW, "cover letter required but could not be generated",
                                               questions=[{"label": f.label, "reason": "cover letter"}], screenshot=shot)
                    elif re.search(r"transcript|academic record|grade report|unofficial record", lab):
                        tp = transcript_path()
                        if tp:
                            self._set_file(page, f, tp)
                            filled.append({"label": f.label, "value": tp.name, "source": "profile:transcript"})
                        elif f.required and not self.handoff:
                            return ApplyResult(JobStatus.NEEDS_REVIEW, "transcript required: upload it in Profile",
                                               questions=[{"label": f.label, "reason": "transcript"}], screenshot=shot)
                    elif re.search(r"resume|\bcv\b|curriculum", lab) or not any(str(x["source"]).startswith("resume") for x in filled):
                        self._set_file(page, f, resume_path)
                        filled.append({"label": f.label, "value": resume_path.name, "source": self._job["resume_src"]})
                    elif f.required and not self.handoff:
                        return ApplyResult(JobStatus.NEEDS_REVIEW, f"unknown required upload: {f.label}",
                                           questions=[{"label": f.label, "reason": "upload"}], screenshot=shot)
                    continue
                if ans.value is None:
                    continue
                ok = self._fill(page, f, ans.value)
                if not ok and f.type in ("text", "textarea", "number") and self._numeric_input(page, f):
                    # a number-only box read as text ("salary expectations" -> "Negotiable" is refused): the
                    # numeric answer for the same question (the posting's range, else the candidate's figure)
                    nf = Field(key=f.key, label=f.label, type="number", required=f.required, description=f.description)
                    alt = self.engine.resolve(nf, ctx)
                    if isinstance(alt, Answer) and alt.value not in (None, "") and re.sub(r"[^\d.]", "", str(alt.value)):
                        ans = Answer(re.sub(r"[^\d.]", "", str(alt.value)), alt.source, alt.sensitive)
                        ok = self._fill(page, f, ans.value)
                if not ok and f.required and self.handoff:
                    unresolved.append({"label": f.label, "key": f.key, "type": f.type, "reason": "could not fill"})
                    continue
                if not ok and f.required:
                    page.screenshot(path=shot, full_page=True)
                    return ApplyResult(JobStatus.NEEDS_REVIEW, f"could not fill '{f.label[:80]}'",
                                       questions=[{"label": f.label, "reason": "widget not fillable", "required": True}],
                                       screenshot=shot)
                filled.append({"label": f.label[:120], "value": "[redacted]" if ans.sensitive else str(ans.value)[:4000],
                               "source": ans.source})
                if ans.source == "generated" and re.search(r"cover", f.label, re.I):
                    cover_generated = True

            # conditional questions can appear after answers: re-extract once
            page.wait_for_timeout(800)
            again = page.evaluate(EXTRACT_JS)
            known = {f.label for f in fields}
            new = [Field(**{k: v for k, v in x.items() if k in Field.__dataclass_fields__}) for x in again
                   if x["label"] and x["label"] not in known and x["type"] != "file"]
            for f in new:
                res = self.engine.resolve(f, ctx)
                if isinstance(res, Unresolved):
                    unresolved.append({"label": f.label, "type": f.type, "options": f.options[:20], "reason": res.reason,
                                       "required": f.required, "key": f.key})
                elif res.value is not None:
                    self._fill(page, f, res.value)
                    filled.append({"label": f.label[:120], "value": "[redacted]" if res.sensitive else str(res.value)[:4000],
                                   "source": res.source})
            if self.handoff:
                return self._handoff_wait(page, prof, filled, unresolved)
            if unresolved and mode != "preserve":
                page.screenshot(path=shot, full_page=True)
                return ApplyResult(JobStatus.NEEDS_REVIEW, "unresolved conditional question(s)", questions=unresolved,
                                   fields=filled, screenshot=shot, resume_version=resume.id)

            # validation: the resume file name must be visible on the page
            if resume_path.name.lower()[:20] not in page.inner_text("body").lower() and \
                    not page.locator(f"text={resume_path.stem[:25]}").count():
                log.info("resume filename not echoed on page (may still be attached)")

            page.screenshot(path=shot, full_page=True)
            if mode == "preserve":
                for x in filled:
                    x.setdefault("provenance", provenance(x.get("source", "")))
                return ApplyResult(
                    JobStatus.CANDIDATE_ACTION, "employer requires the applicant to submit personally",
                    fields=filled, questions=unresolved, screenshot=shot, resume_version=resume.id,
                    cover_letter_generated=cover_generated,
                    intervention={"kind": "submit_personally", "reason": "The employer's wording rules out automated submission.",
                                  "clause": self._job.get("clause"), "url": url, "resume_file": str(resume_path),
                                  "prepared": [{"label": x["label"], "value": x["value"], "provenance": x["provenance"]}
                                               for x in filled],
                                  "questions": [{"label": q["label"], "reason": q["reason"]} for q in unresolved]})
            if not live:
                return ApplyResult(JobStatus.DRY_RUN_OK, "dry run: form completed, not submitted", fields=filled,
                                   screenshot=shot, cover_letter_generated=cover_generated, resume_version=resume.id)

            # ---------------------------------------------------------- submit (live)
            btn = None
            for sel in prof.submit:
                loc = page.locator(sel).first
                if loc.count() and loc.is_visible():
                    btn = loc
                    break
            if btn is None:
                btn = self._find_submit(page)
            if btn is None:
                return ApplyResult(JobStatus.FAILED_RETRYABLE, "submit button not found", fields=filled, screenshot=shot)
            if self._captcha_visible(page):
                return ApplyResult(JobStatus.BLOCKED, "CAPTCHA shown before submit", fields=filled, screenshot=shot)
            on_submit_click()  # durable marker BEFORE the click
            before_url = page.url
            btn.click()
            return self._verify(page, prof, before_url, shot, filled, cover_generated, resume.id)
        except Exception as e:
            try:
                page.screenshot(path=shot, full_page=True)
            except Exception:
                pass
            log.exception("apply failed")
            return ApplyResult(JobStatus.FAILED_RETRYABLE, f"{type(e).__name__}: {str(e)[:200]}", screenshot=shot)
        finally:
            context.close()

    def _apply_workday(self, context, page, url, ctx, live, resume_path, resume, shot) -> ApplyResult:
        from .workday import WorkdayFlow
        try:
            review_first = self.workday_review_first > 0 or self.handoff
            flow = WorkdayFlow(self, page, ctx, url, live or self.handoff, resume_path, self.accounts,
                               self._job.get("job_id"), review_first)
            res = flow.run()
            if self.handoff:
                return self._handoff_wait(page, ATS["workday"], res.fields, [
                    {"label": q.get("label"), "reason": q.get("reason")} for q in (res.questions or [])])
            res.resume_version = resume.id
            try:
                page.screenshot(path=shot, full_page=True)
                res.screenshot = shot
            except Exception:
                pass
            if res.status == JobStatus.CANDIDATE_ACTION and review_first:
                res.intervention = {"kind": "submit_personally", "reason": res.reason, "url": url,
                                    "questions": [], "prepared": [
                                        {"label": f["label"], "value": f["value"], "provenance": f.get("source", "")}
                                        for f in res.fields][:60]}
            return res
        except Exception as e:
            try:
                page.screenshot(path=shot, full_page=True)
            except Exception:
                pass
            log.exception("workday apply failed")
            return ApplyResult(JobStatus.FAILED_RETRYABLE, f"Workday: {type(e).__name__}: {str(e)[:200]}", screenshot=shot)
        finally:
            context.close()

    # ------------------------------------------------------------------ hand-off to the candidate
    def _wait_for_form(self, page, prof: AtsProfile, max_minutes: float = 15) -> None:
        """Finish window: if a bot check or a slow page stands before the form, wait while the candidate
        clears it (the agent never solves it), then continue filling once the form's fields are there."""
        page.bring_to_front()
        deadline = time.time() + max_minutes * 60
        stable = 0
        while time.time() < deadline:
            try:
                body = page.inner_text("body")[:20000]
                blocked = bool(BLOCK_TEXT.search(body)) or self._captcha_visible(page)
                n = page.evaluate("() => document.querySelectorAll('input:not([type=hidden]), textarea, select').length")
            except Exception:
                return
            if not blocked and (n >= 3 or page.locator("input[type=file]").count()):
                stable += 1
                if stable >= 2:  # same answer twice in a row: the page has settled
                    return
            else:
                stable = 0
                if not blocked and prof.pre_click:
                    for sel in prof.pre_click:  # the posting page: open its application form
                        loc = page.locator(sel).first
                        try:
                            if loc.count() and loc.is_visible():
                                loc.click()
                        except Exception:
                            pass
            page.wait_for_timeout(1500)

    def _handoff_wait(self, page, prof: AtsProfile, filled: list[dict], unresolved: list[dict],
                      max_hours: float = 3.0) -> ApplyResult:
        """The form is filled as far as the agent can go. Mark what is left, then wait while the candidate
        finishes it (CAPTCHA, remaining questions, Submit). Nothing here clicks Submit."""
        keys = [u["key"] for u in unresolved if u.get("key")]
        try:
            page.bring_to_front()
            page.evaluate(HIGHLIGHT_JS, keys)
        except Exception:
            pass
        answers: dict[str, str] = {}
        deadline = time.time() + max_hours * 3600
        start_url = page.url
        while time.time() < deadline:
            try:
                if page.is_closed():
                    break
                vals = page.evaluate(READ_VALUES_JS, keys) if keys else {}
                for u in unresolved:
                    v = (vals or {}).get(u.get("key") or "")
                    if v:
                        answers[u["label"]] = v
                body = page.inner_text("body")[:20000]
                moved = page.url != start_url
                if any(re.search(x, page.url, re.I) for x in prof.success_url) or \
                        (moved or not page.locator("input[type=file]").count()) and \
                        any(re.search(x, body, re.I) for x in prof.success_text):
                    return ApplyResult(JobStatus.SUBMITTED_CONFIRMED, "you finished and submitted it",
                                       confirmation="submitted by you from the Finish window", fields=filled,
                                       questions=[{"label": k, "answer": v} for k, v in answers.items()])
                page.wait_for_timeout(2000)
            except Exception:
                break  # window or browser closed
        return ApplyResult(JobStatus.CANDIDATE_ACTION, "Finish window closed before a confirmation showed",
                           fields=filled, questions=[{"label": k, "answer": v} for k, v in answers.items()])

    # ------------------------------------------------------------------ helpers
    def _knockout(self, f: Field) -> Optional[str]:
        """'Do you have at least N years of X?' with N above the candidate's confirmed experience:
        the job needs more experience than the candidate has, so skip it rather than answer."""
        m = KNOCKOUT_YEARS.search(f.label)
        if re.search(r"\b(of age|years old|age)\b", f.label, re.I):
            return None  # "at least 18 years of age" is not an experience requirement
        if not m or not re.search(r"\?|do you have|have you", f.label, re.I):
            return None
        need = int(m.group(2))
        have = self.experience_years
        if have is None:
            return None  # unresolved question will route to review instead
        # Stretch roles (<= 3 years) are applied to with a truthful "No"; bigger gaps are skipped.
        if need > max(have, 3) + 0.5:
            return f"knockout question requires {need}+ years: {f.label[:100]}"
        return None

    def _captcha_visible(self, page) -> bool:
        return challenge_visible(page)

    def _load_combobox_options(self, page, fields: list[Field]) -> None:
        for f in fields:
            if f.type != "combobox" or f.options:
                continue
            try:
                el = page.locator(f'[data-ja="{f.key}"]').first
                el.click(timeout=3000)
                page.wait_for_timeout(400)
                opts = page.locator("[role=option]:visible")
                f.options = [o.strip() for o in opts.all_inner_texts()[:300] if o.strip()]
                page.keyboard.press("Escape")
            except Exception:
                pass

    def _certification_text(self, page) -> list[str]:
        """Short statements inside the application form about AI or automated tools
        (e.g. 'By submitting you certify ...'). The job description itself is not scanned."""
        try:
            return page.evaluate(CERT_JS) or []
        except Exception:
            return []

    def _set_file(self, page, f: Field, path: Path) -> None:  # noqa: D401
        from .pdf import upload_copy
        clean = upload_copy(path, self.profile.first_name, self.profile.last_name)
        page.locator(f'[data-ja="{f.key}"]').first.set_input_files(str(clean))
        page.wait_for_timeout(1500)

    def _cover_letter_file(self, ctx: JobContext, name: str, allow_ai: bool = True) -> Optional[Path]:
        if getattr(self, "cover_override", None) and Path(self.cover_override).exists():
            self._job["cover_src"] = getattr(self, "cover_override_src", None) or "cover:ai"
            return Path(self.cover_override)  # Finish: the letter written for the earlier attempt
        p = self.profile
        text = None
        if allow_ai and p.cover_letter_policy == "llm" and self.cover_letter_fn:
            text = self.cover_letter_fn(ctx, p)
            self._job["cover_src"] = "cover:ai" if text else None
        if not text and p.cover_letter_policy in ("llm", "template") and p.cover_letter_template:
            text = p.cover_letter_template.format(company=ctx.company, title=ctx.title, name=p.full_name)
            self._job["cover_src"] = "cover:candidate"  # the candidate's own letter with names filled in
        if not text and p.cover_letter_policy in ("llm", "template"):
            from ..profile.coverletter import template_cover_letter  # grounded, no AI
            text = template_cover_letter(ctx, p)
            self._job["cover_src"] = "cover:template"
        if not text:
            return None
        path = data_dir() / "exports" / f"cover_letter_{name}.pdf"
        return text_to_pdf(text, path)

    @staticmethod
    def _numeric_input(page, f: Field) -> bool:
        try:
            loc = page.locator(f'[data-ja="{f.key}"]').first
            return (loc.get_attribute("type", timeout=2000) or "").lower() == "number" or \
                (loc.get_attribute("inputmode", timeout=2000) or "").lower() in ("numeric", "decimal")
        except Exception:
            return False

    def _fill(self, page, f: Field, value: Any) -> bool:
        sel = f'[data-ja="{f.key}"]'
        try:
            if f.type in ("text", "textarea", "email", "tel", "url", "number", "date"):
                loc = page.locator(sel).first
                loc.fill(str(value))
                return loc.input_value() != ""
            if f.type == "select":
                page.locator(sel).first.select_option(label=str(value))
                return True
            if f.type == "checkbox":
                page.locator(sel).first.set_checked(bool(value))
                return True
            if f.type in ("radio", "checkbox_group", "button_group"):
                vals = value if isinstance(value, list) else [value]
                ok = False
                for v in vals:
                    if v in f.options:
                        idx = f.options.index(v)
                        opt = page.locator(f'[data-ja-opt="{f.key}:{idx}"]').first
                        if f.type == "button_group":
                            opt.click()
                        else:
                            try:
                                opt.check(timeout=3000)
                            except Exception:
                                opt.click(force=True)
                        ok = True
                return ok
            if f.type == "combobox" and isinstance(value, list):
                return all([self._fill(page, f, v) for v in value]) if value else False
            if f.type == "combobox":
                loc = page.locator(sel).first
                loc.click()
                loc.fill(str(value)[:60])
                page.wait_for_timeout(1200)
                opts = page.locator("[role=option]:visible")
                texts = opts.all_inner_texts()
                target = None
                for i, t in enumerate(texts):
                    if t.strip().lower() == str(value).strip().lower():
                        target = i
                        break
                if target is None:
                    for i, t in enumerate(texts):
                        if str(value).strip().lower() in t.lower():
                            target = i
                            break
                if target is None and texts:
                    from ..profile.answers import choose_option
                    pick = choose_option(texts, str(value))
                    target = texts.index(pick) if pick else None
                if target is None and not re.search(r"location|city", f.label, re.I) and len(str(value).split()) > 1:
                    # searchable lists (schools): search by the most distinctive word, then match fuzzily
                    from ..profile.answers import GENERIC_WORDS, choose_option
                    word = next((w for w in re.findall(r"[A-Za-z]{3,}", str(value)) if w.lower() not in GENERIC_WORDS), None)
                    if word:
                        loc.fill(word)
                        page.wait_for_timeout(1200)
                        texts = opts.all_inner_texts()
                        pick = choose_option(texts, str(value))
                        target = texts.index(pick) if pick else None
                if target is None and re.search(r"location|city|where .* (live|located|based)", f.label, re.I) \
                        and "," in str(value):
                    # Location autocompletes list e.g. "Hoboken, New Jersey, United States": type the city
                    # and pick the suggestion with the same city and state.
                    city, st = [x.strip() for x in str(value).split(",", 1)]
                    names = {st.lower(), US_STATES.get(st.upper(), "").lower()} - {""}
                    any_suggestions = False
                    zip_ = (self.profile.postal_code or "").strip()
                    queries = [city, f"{city}, {st}", f"{city} {US_STATES.get(st.upper(), st)}"] + ([zip_] if zip_ else [])
                    for query in queries:
                        loc.fill("")
                        loc.type(query, delay=40)  # place-search widgets react to key presses, not fill()
                        texts = []
                        for _ in range(8):  # suggestions come from a remote service: wait up to ~4 s
                            page.wait_for_timeout(500)
                            texts = opts.all_inner_texts()
                            if texts:
                                break
                        any_suggestions = any_suggestions or bool(texts)
                        for i, t in enumerate(texts):
                            tl = t.lower()
                            if city.lower() in tl and any(re.search(r"\b" + re.escape(n) + r"\b", tl) for n in names):
                                target = i
                                break
                        if target is None:
                            target = next((i for i, t in enumerate(texts) if city.lower() in t.lower()
                                           or (query == zip_ and zip_ in t)), None)
                        if target is None and query == zip_ and len(texts) == 1 and \
                                any(re.search(r"\b" + re.escape(n) + r"\b", texts[0].lower()) for n in names):
                            target = 0  # the postal code resolved to one place in the right state
                        if target is not None:
                            break
                    if target is None and not any_suggestions:
                        # no suggestion list at all: it is a plain text box with a combobox role. Type the
                        # location as written and move on.
                        loc.fill("")
                        loc.type(str(value), delay=20)
                        page.keyboard.press("Tab")
                        return True
                if target is None and re.search(r"how (did )?you .{0,20}(hear|heard|find|found|learn)|referral source",
                                                f.label, re.I):
                    # a fixed source list filters on typed text: an answer worded unlike every option ("Company
                    # website" vs LinkedIn / Referral / Other) left it empty. Clear the filter, pick from the whole
                    # list the way the answer engine does when it sees the options (Ideasoft, 2026-12-19)
                    from ..profile.answers import _how_heard
                    loc.fill("")
                    page.wait_for_timeout(800)
                    texts = [t.strip() for t in opts.all_inner_texts()]
                    a = _how_heard(self.profile, Field(key=f.key, label=f.label, type="select", options=texts), None)
                    if isinstance(a, Answer) and a.value in texts:
                        target = texts.index(a.value)
                if target is None:
                    page.keyboard.press("Escape")
                    return False
                opts.nth(target).click()
                page.wait_for_timeout(300)
                return True
        except Exception as e:
            log.info("fill failed for %s: %s", f.label[:60], e)
            return False
        return False

    def _email_code(self, page, prof: AtsProfile) -> Optional[ApplyResult]:
        """The portal emailed a code. Read it from Gmail (only mail from this portal or naming this
        employer, received after this application started), type it here, submit again.
        Returns None to keep waiting for the confirmation, or a result if we cannot continue."""
        if not self.mailbox or not getattr(self.mailbox, "ok", False):
            return ApplyResult(JobStatus.BLOCKED, "the employer emailed a verification code; Gmail is not connected "
                               "(run: python -m job_agent google-login)")
        boxes = page.locator("[data-ja-code]")
        n = boxes.count()
        if n > 1:
            # one box per character: count only the one-character boxes (a stray matching input made 9 of 8)
            try:
                singles = [i for i in range(n) if (boxes.nth(i).get_attribute("maxlength") or "") == "1"]
            except Exception:
                singles = []
            if len(singles) > 1 and len(singles) != n:
                boxes = page.locator(",".join(f'[data-ja-code="{i}"]' for i in singles))
                n = len(singles)
        hit = self.mailbox.wait_for_verification(site=self._job["url"], company=self._job.get("company", ""),
                                                 since=self._job["started"], want="code",
                                                 **({"want_len": n} if n > 1 else {}))
        if not hit:
            return ApplyResult(JobStatus.BLOCKED, "the employer emailed a verification code but it did not arrive "
                               "in Gmail within 2.5 minutes")
        code = hit["code"]
        if n > 1:  # one box per character
            if len(code) != n:
                # the portal would keep its submit button disabled: nothing is sent, so say so plainly
                return ApplyResult(JobStatus.FAILED_RETRYABLE, f"the emailed verification code has {len(code)} "
                                   f"characters but the page has {n} code boxes; not submitted")
            for i, ch in enumerate(code):
                boxes.nth(i).fill(ch)

            def typed() -> str:
                try:
                    return "".join((boxes.nth(i).input_value() or "")[:1] for i in range(n))
                except Exception:
                    return ""
            if typed() != code:
                # auto-advancing code boxes can drop a character set with fill(): type it like a person
                for i in range(n):
                    boxes.nth(i).fill("")
                boxes.first.click()
                page.keyboard.type(code, delay=80)
                page.wait_for_timeout(300)
            if typed() != code:
                return ApplyResult(JobStatus.FAILED_RETRYABLE, "the emailed verification code did not take in the "
                                   "page's code boxes; not submitted")
        else:
            boxes.first.fill(code)
        log.info("typed the verification code emailed by %s", hit["from"])
        for sel in prof.submit + ["button:has-text('Verify')", "button:has-text('Confirm')", "button:has-text('Continue')",
                                  "button[type=submit]"]:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible() and loc.is_enabled():
                loc.click()
                break
        return None

    def _find_submit(self, page, prof: Optional[AtsProfile] = None):
        """The submit button, also when it sits below the fold or is worded 'Submit application' / 'Apply'."""
        try:
            page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(500)
        except Exception:
            pass
        for sel in (prof.submit if prof else []):
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                return loc
        for role in ("button", "link"):
            try:
                loc = page.get_by_role(role, name=re.compile(r"^\s*(submit( (my )?application)?|apply( now)?|send application)\s*$",
                                                             re.I)).last
                if loc.count() and loc.is_visible() and loc.is_enabled():
                    return loc
            except Exception:
                continue
        try:
            loc = page.locator("input[type=submit], button[type=submit]").last
            if loc.count() and loc.is_visible():
                return loc
        except Exception:
            pass
        return None

    def _repair_rejected(self, page, labels: list[str]) -> int:
        """Fill the fields the form rejected (often a race / ethnicity menu that appeared after an earlier
        answer, or a menu whose pick did not register) and report how many were set."""
        ctx = self._job.get("ctx")
        if ctx is None:
            return 0
        try:
            fields = [Field(**{k: v for k, v in x.items() if k in Field.__dataclass_fields__})
                      for x in page.evaluate(EXTRACT_JS)]
        except Exception:
            return 0
        want = [norm_text(x) for x in labels if x]
        fixed = 0
        for f in fields:
            lab = norm_text(f.label)
            if f.type == "file" or not lab or not any(w and (w in lab or lab in w) for w in want):
                continue
            res = self.engine.resolve(f, ctx)
            val = res.value if isinstance(res, Answer) else None
            if val is None and f.options and RACE_OR_EEO.search(f.label):
                val = next((o for o in f.options if re.search(r"decline|prefer not|do not wish|don.t wish|not to (say|disclose)",
                                                              o, re.I)), None)
            if val is None:
                continue
            try:
                if self._fill(page, f, val):
                    fixed += 1
            except Exception:
                continue
        log.info("repaired %d rejected field(s) before resubmitting", fixed)
        return fixed

    def _email_link(self, page) -> bool:
        """The portal asks to click a link in an email: open it (same site only) in this browser."""
        if not self.mailbox or not getattr(self.mailbox, "ok", False):
            return False
        hit = self.mailbox.wait_for_verification(site=self._job["url"], company=self._job.get("company", ""),
                                                 since=self._job["started"], want="link", timeout=120)
        if not hit:
            return False
        p2 = page.context.new_page()
        try:
            p2.goto(hit["link"], wait_until="domcontentloaded", timeout=45000)
            p2.wait_for_timeout(3000)
            log.info("opened the verification link emailed by %s", hit["from"])
            return True
        except Exception as e:
            log.info("verification link failed: %s", type(e).__name__)
            return False

    def _verify(self, page, prof: AtsProfile, before_url: str, shot: str, filled, cover, resume_id) -> ApplyResult:
        deadline = time.time() + 25
        code_tried = link_tried = repaired = False
        while time.time() < deadline:
            page.wait_for_timeout(1500)
            url = page.url
            try:
                body = page.inner_text("body")[:20000]
            except Exception:
                body = ""
            if not code_tried and CODE_PROMPT.search(body) and page.evaluate(CODE_INPUTS_JS):
                code_tried = True
                res = self._email_code(page, prof)
                if res is not None:
                    page.screenshot(path=shot, full_page=True)
                    res.fields, res.screenshot, res.resume_version = filled, shot, resume_id
                    return res
                deadline = time.time() + 25
                continue
            if not link_tried and EMAIL_LINK_PROMPT.search(body) and not any(
                    re.search(rx, body, re.I) for rx in prof.success_text):
                link_tried = True
                if self._email_link(page):
                    page.screenshot(path=shot, full_page=True)
                    return ApplyResult(JobStatus.SUBMITTED_CONFIRMED, "confirmed through the link the employer emailed",
                                       confirmation="email verification link opened", fields=filled, screenshot=shot,
                                       cover_letter_generated=cover, resume_version=resume_id)
            if any(re.search(rx, url) for rx in prof.success_url) or any(re.search(rx, body, re.I) for rx in prof.success_text):
                page.screenshot(path=shot, full_page=True)
                conf = None
                m = re.search(r"(confirmation|reference|application) (number|id|#)[:\s]*([A-Z0-9-]{4,})", body, re.I)
                if m:
                    conf = m.group(3)
                return ApplyResult(JobStatus.SUBMITTED_CONFIRMED, "confirmation shown",
                                   confirmation=conf or f"confirmation page: {url[:150]}", fields=filled,
                                   screenshot=shot, cover_letter_generated=cover, resume_version=resume_id)
            if self._captcha_visible(page):
                # invisible checks often clear by themselves: wait before calling it blocked
                state = settle_after_submit(
                    page, lambda: any(re.search(rx, page.url) for rx in prof.success_url) or
                    any(re.search(rx, page.inner_text("body")[:20000], re.I) for rx in prof.success_text),
                    self.verify_wait)
                if state in ("done", "clear"):
                    deadline = max(deadline, time.time() + 10)
                    continue
                page.screenshot(path=shot, full_page=True)
                return ApplyResult(JobStatus.BLOCKED, "CAPTCHA challenge after submit (not bypassed)",
                                   fields=filled, screenshot=shot, resume_version=resume_id)
            banner = url == before_url and FORM_ERROR_BANNER.search(body)
            if url == before_url and (banner or (INVALID_TEXT.search(body) and page.locator("[aria-invalid=true]").count())):
                page.screenshot(path=shot, full_page=True)
                missing = [m.strip()[:160] for m in MISSING_FIELD.findall(body)]
                bad = page.evaluate("""() => Array.from(document.querySelectorAll('[aria-invalid=true]')).slice(0, 8).map(e => {
                    const id = e.id; const lab = id && document.querySelector(`label[for="${id}"]`);
                    const err = e.getAttribute('aria-describedby') && document.getElementById(e.getAttribute('aria-describedby').split(' ')[0]);
                    return [(lab && lab.innerText) || e.getAttribute('aria-label') || e.name || id || 'field',
                            (err && err.innerText) || ''].map(s => (s || '').trim().slice(0, 160)); })""")
                bad = list(bad or []) + [[lab, "missing entry for required field"] for lab in missing
                                         if lab and not any(lab == b[0] for b in (bad or []))]
                if not repaired and bad:
                    repaired = True  # one repair pass: answer the rejected fields again, then submit once more
                    if self._repair_rejected(page, [lab for lab, _ in bad]):
                        btn = self._find_submit(page, prof)
                        if btn is not None:
                            btn.click()
                            deadline = time.time() + 25
                            continue
                qs = [{"label": lab, "reason": "rejected on submit" + (f": {msg}" if msg else "")} for lab, msg in bad] or \
                     [{"label": "validation errors on submit", "reason": "see screenshot"}]
                return ApplyResult(JobStatus.NEEDS_REVIEW, "form rejected input: " + "; ".join(q["label"] for q in qs)[:200],
                                   fields=filled, screenshot=shot, questions=qs)
        page.screenshot(path=shot, full_page=True)
        if self.mailbox and getattr(self.mailbox, "ok", False):
            # no confirmation page: most portals also email a receipt, which settles it
            hit = self.mailbox.wait_for_verification(site=self._job["url"], company=self._job.get("company", ""),
                                                     since=self._job["started"], want="receipt", timeout=120, poll=15)
            if hit:
                return ApplyResult(JobStatus.SUBMITTED_CONFIRMED, "confirmation email received",
                                   confirmation=f"email from {hit['from']}: {hit['receipt'][:120]}", fields=filled,
                                   screenshot=shot, cover_letter_generated=cover, resume_version=resume_id)
        return ApplyResult(JobStatus.SUBMISSION_UNCERTAIN, "no confirmation detected after submit", fields=filled,
                           screenshot=shot, cover_letter_generated=cover, resume_version=resume_id)


def transcript_path() -> Optional[Path]:
    """The candidate's transcript, kept only on their computer: data/documents/transcript.pdf (or .docx)."""
    from ..config import data_dir
    for ext in (".pdf", ".docx", ".png", ".jpg"):
        p = data_dir() / "documents" / f"transcript{ext}"
        if p.exists():
            return p
    return None
