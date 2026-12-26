"""Workday applications (myworkdayjobs.com career sites).

Workday needs a candidate account per employer. The flow:

  job page -> Apply -> Apply Manually -> sign in (saved login) or create an account
  (strong generated password, saved under Logins) -> wizard pages
  (My Information, My Experience, Application Questions, Voluntary Disclosures,
  Self Identify, Review) -> Submit -> confirmation.

Every field goes through the same AnswerEngine as other forms, so the same truthfulness
rules apply: legal and eligibility questions come only from the confirmed profile, anything
unanswerable is collected for the "Needs you" queue. Workday saves each completed page in the
candidate's account, so an application stopped half-way can be finished from the Logins tab.

Workday widgets are found by their data-automation-id attributes, which are stable across tenants.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from ..models import JobStatus
from ..profile.answers import Answer, Field, JobContext, Unresolved, choose_option

if TYPE_CHECKING:  # pragma: no cover
    from .worker import ApplyResult, BrowserWorker

log = logging.getLogger("job_agent.workday")

NEXT = ["[data-automation-id=bottom-navigation-next-button]", "[data-automation-id=pageFooterNextButton]",
        "button:has-text('Save and Continue')", "button:has-text('Next')"]
DONE_TEXT = re.compile(r"application (was |has been )?submitted|thank you for (applying|your application)|"
                       r"successfully submitted|we.ve received your application|congratulations", re.I)
MAINT_TEXT = re.compile(r"(scheduled|undergoing|down for) (system )?maintenance|workday is currently unavailable|"
                        r"service (is )?(temporarily )?unavailable", re.I)
ALREADY_TEXT = re.compile(r"you (have|.ve) already applied|already (submitted|applied) (an application )?for this", re.I)
EXISTS_TEXT = re.compile(r"(account|user).{0,40}already exists|already (have|has) an account|email address is already", re.I)
VERIFY_TEXT = re.compile(r"verify your (account|email)|verification email|check your (email|inbox)|"
                         r"sent (you )?an? (email|link)|activate your account", re.I)
UNVERIFIED_TEXT = re.compile(r"verify your account before you sign in|account (is )?not (yet )?verified|"
                             r"request a (new )?verification email", re.I)
BAD_LOGIN = re.compile(r"wrong email address or password|invalid (user ?name|email|password)|incorrect password|"
                       r"account (is )?locked", re.I)

# One entry per visible question on the current wizard page. Each control is tagged with
# data-ja-wd=<n> so Python can find it again.
FIELDS_JS = r"""() => {
  const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const txt = el => (el ? (el.innerText || el.textContent || '') : '').replace(/\s+/g, ' ').trim();
  const out = [];
  let n = 0;
  const seen = new Set();
  const containers = Array.from(document.querySelectorAll('[data-automation-id^="formField-"], fieldset'));
  for (const c of containers) {
    if (!vis(c) || seen.has(c)) continue;
    // skip a fieldset that wraps other formField containers (handled individually)
    if (c.tagName === 'FIELDSET' && c.querySelector('[data-automation-id^="formField-"]')) continue;
    if (c.closest('[data-ja-skip]')) continue;
    let label = txt(c.querySelector('legend')) || txt(c.querySelector('label')) ||
                c.getAttribute('aria-label') || '';
    const required = /\*\s*$/.test(label) || !!c.querySelector('[aria-required=true],[required]');
    label = label.replace(/\*\s*$/, '').trim();
    const aid = (c.getAttribute('data-automation-id') || '').replace('formField-', '');
    const section = (c.closest('[data-automation-id*="workExperience"],[aria-labelledby*="Work-Experience"]') ? 'employment' :
                     c.closest('[data-automation-id*="education"],[aria-labelledby*="Education"]') ? 'education' : '');
    const f = {i: n, label, required, aid, section, kind: '', options: [], value: ''};
    const radios = c.querySelectorAll('input[type=radio]');
    const checks = c.querySelectorAll('input[type=checkbox]');
    const listbox = c.querySelector('button[aria-haspopup=listbox]');
    const prompt = c.querySelector('[data-automation-id=multiselectInputContainer], input[data-uxi-widget-type=selectinput], [data-automation-id=searchBox]');
    const month = c.querySelector('[data-automation-id=dateSectionMonth-input]');
    const file = c.querySelector('input[type=file]');
    const area = c.querySelector('textarea');
    const input = c.querySelector('input[type=text], input[type=email], input[type=tel], input[type=number], input:not([type])');
    if (file) continue;  // the resume upload is handled separately
    if (radios.length) {
      f.kind = 'radio';
      radios.forEach(r => { const l = r.id && document.querySelector(`label[for="${r.id}"]`);
        f.options.push(txt(l) || r.value || r.getAttribute('aria-label') || ''); r.setAttribute('data-ja-wd', `${n}:${f.options.length - 1}`);
        if (r.checked) f.value = f.options[f.options.length - 1]; });
    } else if (listbox) {
      f.kind = 'select'; listbox.setAttribute('data-ja-wd', String(n));
      f.value = txt(listbox); if (/^select one$/i.test(f.value)) f.value = '';
    } else if (prompt) {
      f.kind = 'prompt'; const inp = c.querySelector('input'); if (inp) inp.setAttribute('data-ja-wd', String(n));
      f.value = txt(c.querySelector('[data-automation-id=selectedItem], [data-automation-id=promptSelectionLabel]'));
    } else if (month) {
      f.kind = 'date';
      const parts = {M: '[data-automation-id=dateSectionMonth-input]', D: '[data-automation-id=dateSectionDay-input]',
                     Y: '[data-automation-id=dateSectionYear-input]'};
      for (const [k, sel] of Object.entries(parts)) { const el = c.querySelector(sel); if (el) el.setAttribute('data-ja-wd', `${n}:${k}`); }
      f.value = month.value || '';
    } else if (checks.length > 1) {
      f.kind = 'checkbox_group';
      checks.forEach((cb, j) => { const l = cb.id && document.querySelector(`label[for="${cb.id}"]`);
        f.options.push(txt(l) || cb.getAttribute('aria-label') || ''); cb.setAttribute('data-ja-wd', `${n}:${j}`); });
    } else if (checks.length === 1) {
      f.kind = 'checkbox'; checks[0].setAttribute('data-ja-wd', String(n)); f.value = checks[0].checked ? 'checked' : '';
      if (!label) label = f.label = txt(checks[0].id && document.querySelector(`label[for="${checks[0].id}"]`)) || txt(c);
    } else if (area) {
      f.kind = 'textarea'; area.setAttribute('data-ja-wd', String(n)); f.value = area.value;
    } else if (input) {
      if (input.getAttribute('data-automation-id') === 'beecatcher') continue;  // honeypot: never touch
      f.kind = 'text'; input.setAttribute('data-ja-wd', String(n)); f.value = input.value;
    } else continue;
    seen.add(c); out.push(f); n++;
  }
  return out;
}"""


HOW_HEARD_ALTS = ["LinkedIn", "Company Website", "Career Site", "Careers Page", "Website", "Job Board", "Internet",
                  "Online", "Other"]

class WorkdayFlow:
    def __init__(self, worker: "BrowserWorker", page, ctx: JobContext, url: str, live: bool,
                 resume_path: Path, accounts: Any, job_id: Optional[int], review_first: bool):
        self.w, self.page, self.ctx, self.url, self.live = worker, page, ctx, url, live
        self.resume_path, self.accounts, self.job_id = resume_path, accounts, job_id
        self.review_first = review_first  # stop at the Review page (prepared, not submitted)
        self.filled: list[dict] = []
        self.unresolved: list[dict] = []
        self.account: Optional[dict] = None

    # ------------------------------------------------------------------ helpers
    def _aid(self, aid: str):
        return self.page.locator(f"[data-automation-id={aid}]").first

    def _visible(self, aid: str) -> bool:
        loc = self._aid(aid)
        try:
            return loc.count() > 0 and loc.is_visible()
        except Exception:
            return False

    def _click(self, loc) -> bool:
        for kw in ({"timeout": 6000}, {"timeout": 4000, "force": True}):
            try:
                loc.click(**kw)
                return True
            except Exception:
                pass
        try:
            loc.evaluate("el => el.click()")
            return True
        except Exception:
            return False

    def _settle(self, ms: int = 1500) -> None:
        try:
            self.page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass
        self.page.wait_for_timeout(ms)

    def _body(self) -> str:
        try:
            return self.page.inner_text("body")[:20000]
        except Exception:
            return ""

    def _bot_check(self) -> bool:
        """Cloudflare's full-page 'Security Check / Verify you are human' that some Workday sites show, or any
        visible challenge. Never solved or clicked: the job is recorded as stopped by a bot check."""
        from .verification import SECURITY_CHECK
        return bool(SECURITY_CHECK.search(self._body()[:3000])) or self.w._captcha_visible(self.page) or self._cf_error()

    def _cf_error(self) -> bool:
        """Cloudflare's own error page ('Sorry, you have been blocked', 'Error 1015 rate limited') in place of the
        site: the site refused this browser. Rested like a bot check, never worked around (2026-12-15)."""
        try:
            if self.page.locator("#cloudflare_error, #cf-error-details, #cf-wrapper, "
                                 "[data-automation-id=cloudflare_error]").count():
                return True
        except Exception:
            pass
        return bool(re.search(r"you have been blocked|you are being rate limited|error (1015|1020|1010|1006)|"
                              r"ray id: ?[0-9a-f]{8,}", self._body()[:3000], re.I))

    def _result(self, status: JobStatus, reason: str, **kw) -> "ApplyResult":
        from .worker import ApplyResult
        qs = kw.pop("questions", None)
        if qs is None:
            qs = self.unresolved
        return ApplyResult(status, reason, fields=self.filled, questions=qs, **kw)

    def _step(self) -> str:
        loc = self._aid("progressBarActiveStep")
        try:
            return re.sub(r"^current step \d+ of \d+\s*", "", loc.inner_text(timeout=3000)).strip() if loc.count() else ""
        except Exception:
            return ""

    # ------------------------------------------------------------------ entry
    def run(self) -> "ApplyResult":
        p = self.page
        p.goto(self.url, wait_until="domcontentloaded", timeout=60000)
        self._settle(2500)
        if self._visible("legalNoticeAcceptButton"):
            self._click(self._aid("legalNoticeAcceptButton"))
        body = self._body()
        if self._bot_check():
            return self._result(JobStatus.BLOCKED, "Workday site refused the browser (Cloudflare block page, bot check, "
                                    "not bypassed)" if self._cf_error() else "CAPTCHA: Workday security check (bot check, not bypassed)")
        if "maintenance" in p.url or MAINT_TEXT.search(body[:3000]):
            return self._result(JobStatus.FAILED_RETRYABLE, "Workday site under maintenance; tried again in 3 hours")
        if re.search(r"(job|posting) (is )?(no longer|not) (available|open)|page (you.re looking for )?(doesn.t|does not) exist", body, re.I):
            return self._result(JobStatus.CLOSED, "Workday posting no longer available")
        if "/apply" not in p.url:
            if not self._open_apply():
                return self._result(JobStatus.FAILED_RETRYABLE, "Workday Apply button not found")
            if self._visible("applyManually"):
                self._click(self._aid("applyManually"))
                self._settle(2500)
        res = self._sign_in()
        if res is not None:
            return res
        return self._wizard()

    def _open_apply(self) -> bool:
        """Workday pages render slowly (more so with many browsers open): wait for the Apply button, then fall
        back to any visible Apply button or link, then to the posting's own /apply address."""
        p = self.page
        try:
            p.locator("[data-automation-id=adventureButton]").first.wait_for(state="visible", timeout=20000)
        except Exception:
            pass
        if self._visible("adventureButton"):
            self._click(self._aid("adventureButton"))
            self._settle()
            return True
        for role in ("button", "link"):
            try:
                loc = p.get_by_role(role, name=re.compile(r"^\s*apply(\s+now)?\s*$", re.I)).first
                if loc.count() and loc.is_visible():
                    self._click(loc)
                    self._settle()
                    return True
            except Exception:
                pass
        m = re.match(r"(https?://[^?#]+?/job/[^?#]+?)/?(?:[?#].*)?$", p.url)
        if m:
            p.goto(m.group(1) + "/apply", wait_until="domcontentloaded", timeout=60000)
            self._settle(2500)
            return "/apply" in p.url and not re.search(r"page (you.re looking for )?(doesn.t|does not) exist",
                                                        self._body(), re.I)
        return False

    # ------------------------------------------------------------------ account
    def _sign_in(self, force: bool = False) -> Optional["ApplyResult"]:
        prof = self.w.profile
        email = prof.email
        if not email:
            return self._result(JobStatus.NEEDS_REVIEW, "no email in profile", questions=[{"label": "Email", "reason": "profile"}])
        self._email_option()
        on_auth = self._visible("createAccountSubmitButton") or self._visible("signInSubmitButton")
        if not on_auth and force and (self._visible("createAccountLink") or self._visible("signInLink")):
            on_auth = True  # an account page that shows only the links to its two forms
        if not on_auth:
            return None  # already signed in, or this tenant lets candidates apply without an account
        if self.accounts is None:
            return self._result(JobStatus.BLOCKED, "Workday needs an account (account store unavailable)")
        acc = self.accounts.get(self.url)
        pw = None
        if acc and acc["username"].lower() == email.lower():
            from ..accounts import get_password
            pw = get_password(acc["host"], acc["username"])
        if pw:
            self.account = acc
            return self._do_sign_in(email, pw)
        if not self.live:
            return self._result(JobStatus.DRY_RUN_OK, "dry run: stopped before creating a Workday account")
        acc, pw, _ = self.accounts.ensure(self.url, email, self.job_id)
        self.account = acc
        if not self._visible("createAccountSubmitButton") and self._visible("createAccountLink"):
            self._click(self._aid("createAccountLink"))
            self._settle(1000)
        self._aid("email").fill(email)
        self._aid("password").fill(pw)
        if self._visible("verifyPassword"):
            self._aid("verifyPassword").fill(pw)
        if self._visible("createAccountCheckbox"):
            cb = self._aid("createAccountCheckbox")
            if not cb.is_checked():
                self._click(cb)
        self._click(self._aid("createAccountSubmitButton"))
        self._settle(3000)
        body = self._body()
        if EXISTS_TEXT.search(body):
            self.accounts.set_status(acc["id"], "exists-unknown-password")
            host = acc["host"]
            return self._result(JobStatus.BLOCKED, f"You already have a Workday account at {host} that the app doesn't "
                                f"have the password for. Add it under Logins (or reset it there), then press Retry.",
                                questions=[{"label": f"Password for your existing account at {host}", "reason": "login"}])
        if VERIFY_TEXT.search(body) and (self._visible("signInSubmitButton") or not self._step()):
            res = self._verify_email()
            if res is not None:
                return res
            return self._do_sign_in(email, pw)
        if self._visible("signInSubmitButton"):  # some tenants return to the sign-in form after creating the account
            return self._do_sign_in(email, pw)
        self.accounts.set_status(acc["id"], "active")
        return None

    def _email_option(self) -> bool:
        """Some sites first ask how to sign in ('Sign in with Google' / 'Sign in with email'): pick email."""
        for loc in (self._aid("SignInWithEmailButton"),
                    self.page.get_by_role("button", name=re.compile(r"sign in with email|continue with email|"
                                                                    r"use (my )?email", re.I)).first):
            try:
                if loc.count() and loc.is_visible():
                    self._click(loc)
                    self._settle(1500)
                    return True
            except Exception:
                continue
        return False

    def _do_sign_in(self, email: str, pw: str, resent: bool = False) -> Optional["ApplyResult"]:
        if not self._visible("signInSubmitButton") and self._visible("signInLink"):
            self._click(self._aid("signInLink"))
            self._settle(1000)
        self._aid("email").fill(email)
        self._aid("password").fill(pw)
        self._click(self._aid("signInSubmitButton"))
        self._settle(3000)
        body = self._body()
        if BAD_LOGIN.search(body):
            return self._result(JobStatus.BLOCKED, "Workday rejected the saved login; check it under Logins",
                                questions=[{"label": "Workday sign-in failed", "reason": "login"}])
        if UNVERIFIED_TEXT.search(body) and not resent:
            # the account was made earlier but its email link was never opened: ask for a new one
            link = self.page.get_by_role("link", name=re.compile(r"resend (account )?verification", re.I)).first
            try:
                if link.count() and link.is_visible():
                    self._click(link)
                    self._settle(2000)
            except Exception:
                pass
            res = self._verify_email()
            if res is not None:
                return res
            return self._do_sign_in(email, pw, resent=True)
        if VERIFY_TEXT.search(body) and self._visible("signInSubmitButton") and not resent:
            res = self._verify_email()
            if res is not None:
                return res
            return self._do_sign_in(email, pw, resent=True)
        if self.account:
            self.accounts.touch(self.account["id"], self.job_id)
        return None

    def _verify_email(self) -> Optional["ApplyResult"]:
        mb = self.w.mailbox
        if not mb or not getattr(mb, "ok", False):
            return self._result(JobStatus.BLOCKED, "Workday emailed an account verification link; Gmail is not connected")
        hit = mb.wait_for_verification(site=self.url, company=self.ctx.company, since=self.w._job["started"],
                                       want="link", timeout=180)
        if not hit:
            return self._result(JobStatus.BLOCKED, "Workday's account verification email did not arrive within 3 minutes")
        p2 = self.page.context.new_page()
        try:
            p2.goto(hit["link"], wait_until="domcontentloaded", timeout=45000)
            p2.wait_for_timeout(3000)
        finally:
            p2.close()
        log.info("verified the Workday account through the emailed link")
        self.page.goto(self.url.rstrip("/") + ("" if "/apply" in self.url else "/apply/applyManually"),
                       wait_until="domcontentloaded", timeout=60000)
        self._settle(2500)
        return None

    # ------------------------------------------------------------------ wizard
    def _wizard(self) -> "ApplyResult":
        last, same, recovered, auth = "", 0, 0, 0
        for _ in range(14):
            if hasattr(self.w, "check_deadline"):
                self.w.check_deadline()
            self._settle()
            step = self._step()
            body = self._body()
            if DONE_TEXT.search(body) and not self._visible("bottom-navigation-next-button"):
                return self._result(JobStatus.SUBMITTED_CONFIRMED, "Workday confirmation shown",
                                    confirmation=f"Workday: {DONE_TEXT.search(body).group(0)}")
            if self._bot_check():
                return self._result(JobStatus.BLOCKED, "Workday site refused the browser (Cloudflare block page, bot check, "
                                    "not bypassed)" if self._cf_error() else "CAPTCHA: Workday security check (bot check, not bypassed)")
            same = same + 1 if step == last else 0
            if same >= 2:
                errs = self._errors()
                return self._result(JobStatus.NEEDS_REVIEW, f"Workday page '{step}' would not continue: "
                                    + "; ".join(errs)[:300], questions=self.unresolved or
                                    [{"label": e, "reason": "Workday error"} for e in errs])
            last = step
            if re.search(r"sign.?in|create account", step, re.I) or self._visible("createAccountSubmitButton") \
                    or self._visible("signInSubmitButton") or (not step and (
                        self._visible("createAccountLink") or self._visible("signInLink"))):
                auth += 1
                if auth > 2:
                    return self._result(JobStatus.FAILED_RETRYABLE, "Workday: the account page would not let us "
                                        f"through ({self._landmarks()})")
                # the account page can be a wizard step of its own (step name "Create Account/Sign In")
                res = self._sign_in(force=True)
                if res is not None:
                    return res
                last, same = "", 0
                continue
            if re.search(r"review", step, re.I):
                return self._review()
            if re.search(r"experience", step, re.I):
                self._resume_and_history()
            if not step:
                hit = self._recover_blank()
                if hit not in (True, False):
                    return hit
                if hit:
                    last, same = "", 0
                    continue
            self._fill_page(step)
            if not self._next():
                if not step and recovered < 2:
                    recovered += 1  # page still loading or an interstitial: give it time, then look again
                    if recovered == 2:  # still an empty page under the site header: load it once more
                        try:
                            self.page.reload(wait_until="domcontentloaded", timeout=45000)
                        except Exception:
                            pass
                    self._settle(5000)
                    last, same = "", 0
                    continue
                return self._result(JobStatus.FAILED_RETRYABLE, f"Workday: no way forward on '{step}' "
                                    f"(page shows: {self._landmarks()})")
        return self._result(JobStatus.NEEDS_REVIEW, "Workday wizard did not finish in 14 pages")

    def _recover_blank(self):
        """No wizard step shown: an 'Apply manually' chooser, a sign-in form, an 'already applied' notice, or
        a page that has not rendered yet. Returns a result, True when something was clicked, or False."""
        body = self._body()
        if "maintenance" in self.page.url or MAINT_TEXT.search(body[:3000]):
            return self._result(JobStatus.FAILED_RETRYABLE, "Workday site under maintenance; tried again in 3 hours")
        if ALREADY_TEXT.search(body):
            return self._result(JobStatus.DUPLICATE, "Workday says you already applied to this job")
        if re.search(r"(job|posting) (is )?(no longer|not) (available|open)", body, re.I):
            return self._result(JobStatus.CLOSED, "Workday posting no longer available")
        for aid in ("applyManually", "adventureButton", "legalNoticeAcceptButton"):
            if self._visible(aid):
                self._click(self._aid(aid))
                self._settle(2500)
                return True
        if self._visible("createAccountSubmitButton") or self._visible("signInSubmitButton"):
            res = self._sign_in()
            return res if res is not None else True
        return False

    def _landmarks(self) -> str:
        """What the page shows when the flow is stuck: the visible buttons and Workday ids, for the log."""
        try:
            return self.page.evaluate("""() => {
              const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
              const ids = Array.from(document.querySelectorAll('[data-automation-id]')).filter(vis)
                .map(e => e.getAttribute('data-automation-id'))
                .filter(a => /button|link|apply|sign|account|step|error|modal|popup/i.test(a));
              const btns = Array.from(document.querySelectorAll('button,a[role=button],[role=button]')).filter(vis)
                .map(e => (e.innerText || e.getAttribute('aria-label') || '').trim()).filter(Boolean);
              return 'ids=' + [...new Set(ids)].slice(0, 15).join(',') + '; buttons=' +
                     [...new Set(btns)].slice(0, 12).join('|') + '; url=' + location.pathname.slice(-60);
            }""")[:500]
        except Exception:
            return "unknown"

    def _next(self) -> bool:
        for sel in NEXT:
            loc = self.page.locator(sel).first
            try:
                if loc.count() and loc.is_visible():
                    return self._click(loc)
            except Exception:
                continue
        return False

    def _errors(self) -> list[str]:
        try:
            return self.page.evaluate("""() => Array.from(document.querySelectorAll(
                '[data-automation-id=errorMessage],[data-automation-id=inputAlert],[data-automation-id=errorBanner] li'))
                .map(e => (e.innerText || '').trim()).filter(Boolean).slice(0, 8)""")
        except Exception:
            return []

    def _review(self) -> "ApplyResult":
        if not self.live:
            return self._result(JobStatus.DRY_RUN_OK, "dry run: Workday application filled up to Review")
        if self.review_first:
            host = self.account["host"] if self.account else "the Workday site"
            return self._result(JobStatus.CANDIDATE_ACTION,
                                f"Workday application filled in and saved in your account at {host}. "
                                "First Workday applications wait for your check: open it, sign in with the saved "
                                "login (Logins tab), review and press Submit.")
        sub = self.page.locator("[data-automation-id=bottom-navigation-next-button]:has-text('Submit'), "
                                "button:has-text('Submit')").first
        if not (sub.count() and sub.is_visible()):
            return self._result(JobStatus.FAILED_RETRYABLE, "Workday Submit button not found on Review")
        self.w._job["on_submit_click"]()
        self._click(sub)
        deadline = time.time() + 30
        while time.time() < deadline:
            self.page.wait_for_timeout(2000)
            body = self._body()
            if DONE_TEXT.search(body):
                return self._result(JobStatus.SUBMITTED_CONFIRMED, "Workday confirmation shown",
                                    confirmation=f"Workday: {DONE_TEXT.search(body).group(0)}")
            errs = self._errors()
            if errs:
                return self._result(JobStatus.NEEDS_REVIEW, "Workday rejected the submission: " + "; ".join(errs)[:300],
                                    questions=[{"label": e, "reason": "Workday error"} for e in errs])
        return self._result(JobStatus.SUBMISSION_UNCERTAIN, "no Workday confirmation detected after submit")

    # ------------------------------------------------------------------ My Experience
    def _resume_and_history(self) -> None:
        page = self.page
        try:
            up = page.locator("input[type=file]").first
            already = page.locator("[data-automation-id=file-upload-successful], [data-automation-id=file-upload-item]")
            if up.count() and not already.count():
                from .pdf import upload_copy
                up.set_input_files(str(upload_copy(self.resume_path, self.w.profile.first_name, self.w.profile.last_name)))
                self.filled.append({"label": "Resume", "value": f"{self.w.profile.first_name}_{self.w.profile.last_name}_Resume.pdf", "source": "resume"})
                self._settle(4000)  # Workday parses the resume and may prefill history
        except Exception as e:
            log.info("workday resume upload: %s", e)
        prof = self.w.profile
        self._add_history("workExperience", "Work Experience", prof.experience, self._fill_job)
        self._fill_blank_jobs(prof.experience)
        self._add_history("education", "Education", prof.education, self._fill_school)

    def _fill_blank_jobs(self, items: list) -> None:
        """Workday's resume parser (or an earlier try) can leave work-experience panels with an empty Job Title
        or Company. _add_history skips panels that already exist and the generic page filler skips the
        employment section, so those required fields stayed empty and the page would not continue
        (2026-12-26). Fill each blank one from the matching resume entry: matched by the panel's company when
        it is filled in, else by position; a panel whose company matches no entry is left alone."""
        page = self.page
        try:
            titles = page.locator("input[data-automation-id*='jobTitle'], input[id*='jobTitle']")
            comps = page.locator("input[data-automation-id*='company'], input[id*='company']")
            n_comp = comps.count()
            for i in range(titles.count()):
                title = titles.nth(i)
                comp = comps.nth(i) if i < n_comp else None
                have_comp = (comp.input_value() or "").strip() if comp is not None else ""
                if have_comp:
                    key = have_comp.lower()
                    item = next((e for e in items if e.company and (e.company.lower() in key
                                                                    or key in e.company.lower())), None)
                else:
                    item = items[i] if i < len(items) else None
                if item is None:
                    continue
                if item.title and title.is_visible() and not title.input_value():
                    title.fill(item.title)
                    self.filled.append({"label": f"Work experience: {item.company} (job title)", "value": item.title,
                                        "source": "resume:history", "provenance": "candidate"})
                if comp is not None and not have_comp and item.company and comp.is_visible():
                    comp.fill(item.company)
        except Exception as e:
            log.info("workday blank job fields: %s", e)

    def _section_count(self, key: str) -> int:
        return self.page.locator(f"[data-automation-id^='{key}-']").count()

    def _add_history(self, key: str, title: str, items: list, filler) -> None:
        page = self.page
        try:
            have = page.locator(f"[data-automation-id^='{key}-'] [data-automation-id=panelSetHeader], "
                                f"div[role=group][aria-labelledby*='{title.replace(' ', '-')}']").count()
            for i, item in enumerate(items[:4]):
                if i < have:
                    continue
                add = page.locator(f"[aria-label='Add {title}'], [aria-label='Add Another {title}'], "
                                   f"[data-automation-id*='{key}'] button:has-text('Add')").first
                if not (add.count() and add.is_visible()):
                    break
                self._click(add)
                page.wait_for_timeout(1200)
                filler(item)
        except Exception as e:
            log.info("workday %s: %s", key, e)

    def _set_text(self, aid_part: str, value: str, scope=None) -> None:
        if not value:
            return
        root = scope or self.page
        loc = root.locator(f"input[data-automation-id*='{aid_part}'], textarea[data-automation-id*='{aid_part}'], "
                           f"input[id*='{aid_part}'], textarea[id*='{aid_part}']").last
        if loc.count() and loc.is_visible() and not loc.input_value():
            loc.fill(value)

    def _set_month_year(self, which: str, ym: str) -> None:
        m = re.match(r"(\d{4})-(\d{2})", ym or "")
        if not m:
            return
        box = self.page.locator(f"[data-automation-id*='{which}'] , [id*='{which}']").last
        try:
            mm = box.locator("[data-automation-id=dateSectionMonth-input]").first
            yy = box.locator("[data-automation-id=dateSectionYear-input]").first
            if mm.count():
                mm.click()
                mm.type(m.group(2))
            if yy.count():
                yy.click()
                yy.type(m.group(1))
        except Exception as e:
            log.info("workday date %s: %s", which, e)

    def _fill_job(self, e) -> None:
        self._set_text("jobTitle", e.title)
        self._set_text("company", e.company)
        self._set_text("location", getattr(e, "location", "") or "")
        current = not e.end or str(e.end).lower() in ("present", "current")
        if current:
            cb = self.page.locator("input[type=checkbox][data-automation-id*='currentlyWorkHere'], "
                                   "input[type=checkbox][id*='currentlyWorkHere']").last
            if cb.count() and not cb.is_checked():
                self._click(cb)
        self._set_month_year("startDate", e.start)
        if not current:
            self._set_month_year("endDate", e.end)
        self._set_text("roleDescription", "\n".join(e.bullets))
        self.filled.append({"label": f"Work experience: {e.company}", "value": e.title, "source": "resume:history",
                            "provenance": "candidate"})

    def _fill_school(self, ed) -> None:
        page = self.page
        school = page.locator("[data-automation-id*='school'] input, [id*='school'] input, input[id*='school']").last
        if school.count() and school.is_visible():
            self._prompt_select(school, ed.school)
        deg = page.locator("[data-automation-id*='degree'] button[aria-haspopup=listbox], "
                           "button[aria-haspopup=listbox][id*='degree']").last
        if deg.count() and deg.is_visible():
            self._listbox_choose(deg, ed.degree)
        fos = page.locator("[data-automation-id*='fieldOfStudy'] input, input[id*='fieldOfStudy']").last
        if fos.count() and fos.is_visible() and ed.field:
            self._prompt_select(fos, ed.field)
        self._set_text("gradeAverage", getattr(ed, "gpa", "") or "")
        self.filled.append({"label": f"Education: {ed.school}", "value": ed.degree, "source": "resume:history",
                            "provenance": "candidate"})

    # ------------------------------------------------------------------ widgets
    def _listbox_options(self, btn) -> list[str]:
        self._click(btn)
        self.page.wait_for_timeout(700)
        return self._visible_options("[role=listbox] [role=option], [data-automation-id=promptOption]")

    def _visible_options(self, selector: str) -> list[str]:
        try:
            return self.page.evaluate("""sel => Array.from(document.querySelectorAll(sel)).filter(e => {
                const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
                .map(e => (e.innerText || '').trim()).filter(Boolean)""", selector)
        except Exception:
            return []

    def _listbox_choose(self, btn, value: Any, options: Optional[list[str]] = None) -> Optional[str]:
        opts = options or self._listbox_options(btn)
        if options:
            self._click(btn)
            self.page.wait_for_timeout(700)
        pick = choose_option(opts, value) if opts else None
        if not pick:
            self.page.keyboard.press("Escape")
            return None
        loc = self.page.locator("[role=listbox] [role=option]:visible", has_text=pick).first
        if not loc.count():
            loc = self.page.locator("[data-automation-id=promptOption]:visible", has_text=pick).first
        self._click(loc)
        self.page.wait_for_timeout(500)
        return pick

    def _prompt_select(self, inp, value: str) -> Optional[str]:
        """Workday's search-and-pick prompt (e.g. School, How did you hear about us)."""
        try:
            inp.click()
            inp.fill(value)
            inp.press("Enter")
            self.page.wait_for_timeout(1500)
            texts = self._visible_options("[data-automation-id=promptOption], [role=option]")
            pick = choose_option(texts, value) if texts else None
            if not pick and texts:
                # no match for e.g. the school name: Workday tenants usually offer "Other"
                pick = next((t for t in texts if re.fullmatch(r"other.*", t, re.I)), None)
            if pick:
                self._click(self.page.locator("[data-automation-id=promptOption]:visible, [role=option]:visible", has_text=pick).first)
                self.page.wait_for_timeout(600)
                return pick
            inp.press("Escape")
        except Exception as e:
            log.info("workday prompt %s: %s", value, e)
        return None

    def _prompt_browse(self, inp, value: str) -> Optional[str]:
        """Open the prompt without typing and walk its categories (e.g. 'Job Board' > 'LinkedIn')."""
        try:
            inp.click()
            inp.fill("")
            self.page.wait_for_timeout(1000)
            for _ in range(3):
                texts = self._visible_options("[data-automation-id=promptOption], [role=option]")
                if not texts:
                    break
                pick = choose_option(texts, value)
                if not pick:
                    break
                self._click(self.page.locator("[data-automation-id=promptOption]:visible, [role=option]:visible",
                                              has_text=pick).first)
                self.page.wait_for_timeout(800)
                if not self._visible_options("[data-automation-id=promptOption], [role=option]"):
                    return pick  # a leaf was chosen and the list closed
            inp.press("Escape")
        except Exception as e:
            log.info("workday prompt browse %s: %s", value, e)
        return None

    # ------------------------------------------------------------------ generic page
    def _fill_page(self, step: str) -> None:
        try:
            fields = self.page.evaluate(FIELDS_JS)
        except Exception as e:
            log.info("workday fields: %s", e)
            return
        for f in fields:
            if f["value"] and f["kind"] not in ("checkbox_group",):
                continue  # prefilled (e.g. from the resume or a previous application)
            if not f["label"]:
                continue
            if f["section"] in ("employment", "education"):
                continue  # filled from the resume by _fill_job / _fill_school
            ftype = {"radio": "radio", "select": "select", "prompt": "select", "checkbox": "checkbox",
                     "checkbox_group": "checkbox_group", "textarea": "textarea", "date": "date"}.get(f["kind"], "text")
            opts = f["options"]
            sel = f"[data-ja-wd='{f['i']}']"
            if f["kind"] == "select":
                opts = self._listbox_options(self.page.locator(sel).first)
                self.page.keyboard.press("Escape")
            if f["kind"] == "date" and re.search(r"today|signature|date", f["label"], re.I):
                self._fill_date(f["i"], date.today())
                self.filled.append({"label": f["label"], "value": date.today().isoformat(), "source": "default:today"})
                continue
            fld = Field(key=f"wd{f['i']}", label=f["label"], type=ftype, required=f["required"], options=opts)
            ans = self.w.engine.resolve(fld, self.ctx)
            if isinstance(ans, Unresolved):
                if f["required"]:
                    self.unresolved.append({"label": f["label"], "reason": ans.reason, "options": opts[:20]})
                continue
            if ans.value in (None, ""):
                continue
            ok = self._apply(f, sel, ans, opts)
            if ok:
                self.filled.append({"label": f["label"], "value": "(hidden)" if ans.sensitive else ok,
                                    "source": ans.source})
            elif f["required"]:
                self.unresolved.append({"label": f["label"], "reason": f"could not set '{ans.value}'", "options": opts[:20]})

    def _apply(self, f: dict, sel: str, ans: Answer, opts: list[str]) -> Optional[str]:
        page, v = self.page, ans.value
        try:
            if f["kind"] in ("text", "textarea"):
                page.locator(sel).first.fill(str(v))
                return str(v)
            if f["kind"] == "select":
                return self._listbox_choose(page.locator(sel).first, v, opts)
            if f["kind"] == "prompt":
                got = self._prompt_select(page.locator(sel).first, str(v))
                if not got and re.search(r"hear|source|find (out|this)|learn about", f["label"], re.I):
                    for alt in HOW_HEARD_ALTS:  # tenants name these differently; any truthful source works
                        if alt.lower() == str(v).lower():
                            continue
                        got = self._prompt_select(page.locator(sel).first, alt) or self._prompt_browse(
                            page.locator(sel).first, alt)
                        if got:
                            break
                if not got and re.search(r"country (phone )?code|phone country", f["label"], re.I):
                    for alt in ("United States of America (+1)", "United States of America", "United States", "+1"):
                        got = self._prompt_select(page.locator(sel).first, alt)
                        if got:
                            break
                return got
            if f["kind"] == "radio":
                pick = choose_option(opts, v)
                if pick is None:
                    return None
                self._click(page.locator(f"[data-ja-wd='{f['i']}:{opts.index(pick)}']").first)
                return pick
            if f["kind"] == "checkbox":
                want = v is True or str(v).lower() in ("yes", "true", "i agree", "agree", "checked") or bool(
                    re.search(r"acknowledge|agree|consent|certif|confirm", str(v), re.I))
                cb = page.locator(sel).first
                if want and not cb.is_checked():
                    self._click(cb)
                return "checked" if want else "unchecked"
            if f["kind"] == "checkbox_group":
                vals = v if isinstance(v, list) else [v]
                done = []
                for item in vals:
                    pick = choose_option(opts, item)
                    if pick is not None:
                        self._click(page.locator(f"[data-ja-wd='{f['i']}:{opts.index(pick)}']").first)
                        done.append(pick)
                return ", ".join(done) or None
            if f["kind"] == "date":
                m = re.match(r"(\d{4})-(\d{2})(?:-(\d{2}))?", str(v))
                if m:
                    self._fill_date(f["i"], date(int(m.group(1)), int(m.group(2)), int(m.group(3) or 1)))
                    return str(v)
        except Exception as e:
            log.info("workday set %s: %s", f["label"][:60], e)
        return None

    def _fill_date(self, i: int, d: date) -> None:
        """Workday covers the date inputs with a display overlay, so a plain click can wait out Playwright's 30s
        timeout and end the whole application (2026-12-15). Click through _click's fallbacks and keep one
        stubborn date field from stopping the page; Workday reports it if it stays empty."""
        for part, val in (("M", f"{d.month:02d}"), ("D", f"{d.day:02d}"), ("Y", str(d.year))):
            try:
                loc = self.page.locator(f"[data-ja-wd='{i}:{part}']").first
                if loc.count():
                    self._click(loc)
                    loc.type(val, timeout=6000)
            except Exception as e:
                log.info("workday date part %s: %s", part, e)
