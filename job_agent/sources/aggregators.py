"""Terms-compliant coverage of boards that forbid scraping or bots
(LinkedIn, Indeed, Glassdoor, ZipRecruiter, ...).

The agent never logs in to, scrapes, or applies on those sites. Instead:

  * google_jobs  - Google's job search results (which index LinkedIn, Indeed,
                   ZipRecruiter, Glassdoor and employer sites) through SerpApi's
                   licensed Google Jobs API. Each result lists "apply options";
                   the employer's own link is used for applying.
  * email_alerts - Job-alert emails the candidate already receives from those
                   boards (LinkedIn Job Alerts, Indeed, Glassdoor, ZipRecruiter,
                   Dice, Built In...) are read from the candidate's own mailbox
                   over IMAP. Only company/title/location are extracted.

Either way the pipeline resolves the listing to the employer's ATS posting
(see resolver.py) and applies there. Listings with no reachable employer
application are recorded as SKIPPED, never queued for manual applying.
"""
from __future__ import annotations

import email
import hashlib
import imaplib
import os
import re
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.utils import parsedate_to_datetime
from typing import Iterator, Optional

from ..http import html_to_text
from ..models import RawJob
from .base import Source, log, parse_ats_url, register
from .feeds import _attach_ats

_AGG_DOMAINS = ("linkedin.", "indeed.", "glassdoor.", "ziprecruiter.", "monster.", "careerbuilder.",
                "simplyhired.", "talent.com", "jooble.", "lensa.", "dice.com", "builtin", "wellfound.", "bebee.",
                "jobright", "learn4good", "salary.com", "adzuna.", "snagajob", "teal", "whatjobs", "upwork")


def _relative_age(s: str) -> Optional[datetime]:
    m = re.search(r"(\d+)\s*(minute|hour|day|week|month)", s or "", re.I)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2).lower()
    delta = {"minute": timedelta(minutes=n), "hour": timedelta(hours=n), "day": timedelta(days=n),
             "week": timedelta(weeks=n), "month": timedelta(days=30 * n)}[unit]
    return datetime.now(timezone.utc) - delta


@register
class GoogleJobs(Source):
    id = "google_jobs"
    name = "Google Jobs (via SerpApi) - covers LinkedIn, Indeed, Glassdoor, ZipRecruiter listings"
    kind = "api"
    category = "general"
    homepage = "https://serpapi.com/google-jobs-api"
    requires_env = ("SERPAPI_API_KEY",)
    min_interval_minutes = 240  # ~6 runs a day of 8 searches: fits the daily search budget
    notes = ("Licensed search API over Google's job index, which includes LinkedIn/Indeed/ZipRecruiter/Glassdoor "
             "postings. Applies through the employer link from apply_options.")

    def fetch(self) -> Iterator[RawJob]:
        key = os.environ["SERPAPI_API_KEY"]
        queries = self.options.get("queries", [
            "software engineer entry level", "junior software engineer", "new grad software engineer",
            "software developer", "backend engineer junior", "AI engineer", "machine learning engineer entry level",
            "quantitative developer", "data engineer junior", "full stack engineer"])
        locations = self.options.get("locations", ["New York, New York, United States", "New Jersey, United States"])
        max_pages = int(self.options.get("max_pages", 1))
        per_run = int(self.options.get("queries_per_run", 4))
        if per_run and len(queries) > per_run:
            # spread the daily search budget: a different slice of the queries every run
            from datetime import datetime
            k = (datetime.now().timetuple().tm_yday * 24 + datetime.now().hour) % len(queries)
            queries = (queries[k:] + queries[:k])[:per_run]
        chips = self.options.get("chips", "")  # e.g. "date_posted:week"; empty = any age (fresh ranked first)
        for q in queries:
            for loc in locations:
                token = None
                for _ in range(max_pages):
                    from ..usage import record_serp, serp_allowed
                    if not serp_allowed(self.ctx.settings.api_budget):
                        log.warning("SerpApi daily search budget reached")
                        return
                    record_serp()
                    params = {"engine": "google_jobs", "q": q, "location": loc, "api_key": key, "hl": "en"}
                    if chips:
                        params["chips"] = chips
                    if token:
                        params["next_page_token"] = token
                    data = self.ctx.http.get_json("https://serpapi.com/search.json", params=params)
                    for j in data.get("jobs_results", []):
                        title = j.get("title", "")
                        if not self.ctx.title_filter(title):
                            continue
                        opts = j.get("apply_options") or []
                        links = [o.get("link", "") for o in opts]
                        employer = [l for l in links if l and not any(d in l for d in _AGG_DOMAINS)]
                        ext = j.get("detected_extensions") or {}
                        via = j.get("via", "")
                        jid = j.get("job_id") or hashlib.sha1(f"{j.get('company_name')}{title}".encode()).hexdigest()
                        job = RawJob(
                            source=self.id, source_job_id=jid[:200], company=j.get("company_name", ""), title=title,
                            location=j.get("location", ""), description=j.get("description", ""),
                            url=(j.get("share_link") or (links[0] if links else "")),
                            apply_url=employer[0] if employer else "",
                            posted_at=_relative_age(ext.get("posted_at", "")),
                            workplace_type="remote" if ext.get("work_from_home") else None,
                            employment_type=ext.get("schedule_type"), salary=ext.get("salary"),
                            extra={"via": via, "apply_options": opts[:8]})
                        yield _attach_ats(job, *links)
                    token = (data.get("serpapi_pagination") or {}).get("next_page_token")
                    if not token:
                        break


# ---------------------------------------------------------------- job alert emails
ALERT_SENDERS = {
    "linkedin": ("jobalerts-noreply@linkedin.com", "jobs-noreply@linkedin.com", "jobs-listings@linkedin.com"),
    "indeed": ("alert@indeed.com", "noreply@indeed.com", "jobalerts@indeed.com"),
    "glassdoor": ("noreply@glassdoor.com", "jobalerts@glassdoor.com"),
    "ziprecruiter": ("alerts@ziprecruiter.com", "noreply@ziprecruiter.com"),
    "dice": ("jobalerts@dice.com", "noreply@dice.com"),
    "builtin": ("support@builtin.com", "jobs@builtin.com", "notifications@builtin.com"),
    "wellfound": ("team@hi.wellfound.com", "noreply@wellfound.com"),
    "handshake": ("noreply@joinhandshake.com",),
    "monster": ("monster@notifications.monster.com",),
    "simplify": ("hello@simplify.jobs", "jobs@simplify.jobs"),
    "jobright": ("noreply@jobright.ai", "service@jobright.ai"),
}

_LOC_HINT = re.compile(r"(remote|hybrid|on-site|onsite|,\s*[A-Z]{2}\b|new york|united states|metropolitan)", re.I)
_JOB_LINK = re.compile(r"https?://\S*(?:/jobs/view/|/rc/clk|/viewjob|/job-listing|/jobs/detail|/job/|/jobs/)\S*", re.I)


def parse_alert_text(text: str) -> list[dict]:
    """Extract {title, company, location, link} cards from a job-alert email's text.

    Alert emails list cards as consecutive short lines (title, company, location)
    followed by a link. We take the 3 non-empty lines preceding each job link.
    """
    lines = [l.strip() for l in text.splitlines()]
    cards, buf = [], []
    for line in lines:
        if not line:
            continue
        m = _JOB_LINK.search(line)
        if m:
            cand = [b for b in buf if not b.lower().startswith(("view job", "apply", "see more", "new", "actively"))]
            cand = [b for b in cand if 2 < len(b) < 120 and "http" not in b]
            if len(cand) >= 2:
                tail = cand[-3:]
                if len(tail) == 3 and _LOC_HINT.search(tail[2]):
                    title, company, location = tail
                elif _LOC_HINT.search(tail[-1]) and len(tail) >= 2 and "·" in tail[-1]:
                    title = tail[-2]
                    company, _, location = tail[-1].partition("·")
                else:
                    title, company, location = tail[-2], tail[-1], ""
                cards.append({"title": title.strip(), "company": company.strip(" ·-"),
                              "location": location.strip(" ·-"), "link": m.group(0)})
            buf = []
        else:
            buf.append(line)
            buf = buf[-6:]
    return cards


@register
class EmailAlerts(Source):
    id = "email_alerts"
    name = "Job-alert emails (LinkedIn, Indeed, Glassdoor, ZipRecruiter, Dice, Built In, Wellfound, Handshake...)"
    kind = "feed"
    category = "general"
    homepage = ""
    requires_env = ("ALERTS_IMAP_USER", "ALERTS_IMAP_PASSWORD")
    notes = ("Reads alert emails the candidate already receives: through the Google sign-in (read-only Gmail), "
             "or over IMAP with an app password. Never visits the board; listings are resolved to the employer's ATS.")

    @classmethod
    def missing_requirements(cls) -> list[str]:
        from ..mailbox import available
        if available():
            return []
        return super().missing_requirements()

    def _decode(self, v: str) -> str:
        out = []
        for part, enc in decode_header(v or ""):
            out.append(part.decode(enc or "utf-8", "replace") if isinstance(part, bytes) else part)
        return "".join(out)

    def fetch(self) -> Iterator[RawJob]:
        if not os.environ.get("ALERTS_IMAP_PASSWORD"):
            from ..mailbox import Mailbox
            mb = Mailbox()
            if mb.ok:
                yield from self._fetch_gmail(mb)
                return
        yield from self._fetch_imap()

    def _fetch_gmail(self, mb) -> Iterator[RawJob]:
        days = int(self.options.get("days", 3))
        for board, senders in ALERT_SENDERS.items():
            if board in self.options.get("disabled_boards", []):
                continue
            q = f"newer_than:{days}d (" + " OR ".join(f"from:{x}" for x in senders) + ")"
            for msg in mb.raw_messages(q, int(self.options.get("max_per_board", 40))):
                yield from self._jobs_from_message(board, msg)

    def _fetch_imap(self) -> Iterator[RawJob]:
        host = os.environ.get("ALERTS_IMAP_HOST", "imap.gmail.com")
        box = imaplib.IMAP4_SSL(host)
        try:
            box.login(os.environ["ALERTS_IMAP_USER"], os.environ["ALERTS_IMAP_PASSWORD"])
            box.select(os.environ.get("ALERTS_IMAP_FOLDER", "INBOX"), readonly=True)
            since = (datetime.now() - timedelta(days=int(self.options.get("days", 3)))).strftime("%d-%b-%Y")
            for board, senders in ALERT_SENDERS.items():
                if board in self.options.get("disabled_boards", []):
                    continue
                for sender in senders:
                    typ, ids = box.search(None, f'(FROM "{sender}" SINCE {since})')
                    for mid in (ids[0].split() if typ == "OK" and ids and ids[0] else []):
                        typ, msg_data = box.fetch(mid, "(RFC822)")
                        if typ != "OK":
                            continue
                        msg = email.message_from_bytes(msg_data[0][1])
                        yield from self._jobs_from_message(board, msg)
        finally:
            try:
                box.logout()
            except Exception:
                pass

    def _jobs_from_message(self, board: str, msg) -> Iterator[RawJob]:
        try:
            sent = parsedate_to_datetime(msg.get("Date"))
        except Exception:
            sent = None
        text = ""
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype in ("text/plain", "text/html") and not part.get_filename():
                payload = part.get_payload(decode=True) or b""
                body = payload.decode(part.get_content_charset() or "utf-8", "replace")
                if ctype == "text/plain":
                    text = body
                    break
                text = text or html_to_text(re.sub(r'<a [^>]*href="([^"]+)"[^>]*>', r"\n\1\n", body))
        for card in parse_alert_text(text):
            if not self.ctx.title_filter(card["title"]):
                continue
            key = hashlib.sha1(f"{board}|{card['company']}|{card['title']}|{card['location']}".encode()).hexdigest()
            yield RawJob(
                source=self.id, source_job_id=key[:24], company=card["company"], title=card["title"],
                location=card["location"], url=card["link"], posted_at=None,
                extra={"board": board, "alert_sent_at": sent.isoformat() if sent else None})
