from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


class JobStatus(str, Enum):
    DISCOVERED = "DISCOVERED"
    QUALIFIED = "QUALIFIED"
    REJECTED = "REJECTED"  # failed a hard gate or below threshold
    DUPLICATE = "DUPLICATE"
    IN_PROGRESS = "IN_PROGRESS"
    DRY_RUN_OK = "DRY_RUN_OK"
    SUBMITTED_CONFIRMED = "SUBMITTED_CONFIRMED"
    SUBMISSION_UNCERTAIN = "SUBMISSION_UNCERTAIN"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    CANDIDATE_ACTION = "CANDIDATE_ACTION"  # prepared, but the employer requires the candidate to submit personally
    BLOCKED = "BLOCKED"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    CLOSED = "CLOSED"
    UNSUPPORTED = "UNSUPPORTED"  # no automated submitter for this site (discovery only)
    PARKED = "PARKED"  # needs the candidate, but today's allowance is used: shown on a later day, best first


TERMINAL = {
    JobStatus.SUBMITTED_CONFIRMED,
    JobStatus.SUBMISSION_UNCERTAIN,  # never blind-retry
    JobStatus.REJECTED,
    JobStatus.DUPLICATE,
    JobStatus.CLOSED,
    JobStatus.FAILED,
    JobStatus.SKIPPED,
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def norm_text(s: str) -> str:
    s = (s or "").lower()
    s = re.sub(r"[^a-z0-9+#]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


class RawJob(BaseModel):
    """What a source adapter returns. Everything else is derived."""

    source: str  # adapter id, e.g. "greenhouse"
    source_job_id: str
    company: str
    title: str
    location: str = ""
    description: str = ""  # plain text
    url: str  # posting URL on the source
    apply_url: str = ""  # direct application URL if known
    ats: Optional[str] = None  # greenhouse/lever/ashby/... when the posting is on an ATS
    ats_company: Optional[str] = None  # ATS board slug
    ats_job_id: Optional[str] = None
    posted_at: Optional[datetime] = None  # None = unknown; never substituted with first_seen
    workplace_type: Optional[str] = None  # onsite / hybrid / remote / None
    employment_type: Optional[str] = None
    salary: Optional[str] = None
    department: Optional[str] = None
    recruiter_contact: Optional[str] = None
    extra: dict[str, Any] = Field(default_factory=dict)

    def dedupe_keys(self) -> list[str]:
        keys = []
        if self.ats and self.ats_company and self.ats_job_id:
            keys.append(f"ats:{self.ats}:{self.ats_company.lower()}:{self.ats_job_id}")
        if self.apply_url:
            keys.append("url:" + canonical_url(self.apply_url))
        keys.append("url:" + canonical_url(self.url))
        keys.append("fuzzy:" + fuzzy_key(self.company, self.title, self.location))
        return keys


def canonical_url(url: str) -> str:
    u = (url or "").strip().lower()
    u = re.sub(r"^https?://(www\.)?", "", u)
    u = u.split("#")[0]
    # keep identifying query params only for known patterns
    if "?" in u:
        base, q = u.split("?", 1)
        keep = [p for p in q.split("&") if p.startswith(("gh_jid=", "jobid=", "id="))]
        u = base + ("?" + "&".join(keep) if keep else "")
    return u.rstrip("/")


_CORP = re.compile(r"\b(inc|llc|ltd|corp|corporation|co|company|technologies|technology|labs|group|holdings)\b")


_ROLE_NOISE = re.compile(
    r"\b(remote|hybrid|on-?site|in[- ]office|us|usa|united states|new york( city)?|nyc|ny|manhattan|brooklyn|"
    r"new jersey|nj|jersey city|hoboken|san francisco|sf|seattle|austin|boston|chicago|los angeles|la|"
    r"[a-z]{2}-\d+|req(uisition)?\s*#?\s*\w*\d\w*|r\d{4,}|\d{4,}|job id\s*\w+)\b", re.I)


def role_key(company: str, title: str) -> str:
    """The same role, however it's posted: 'Software Engineer (NYC) - Remote' and 'Software Engineer, New York'
    are one role; 'Software Engineer, Payments' and 'Software Engineer, Infra' are two."""
    c = _CORP.sub("", norm_text(company)).replace(" ", "")
    t = re.sub(r"[\(\[\{][^\)\]\}]*[\)\]\}]", " ", (title or "").lower())  # (NYC), [Remote], {2026}
    t = _ROLE_NOISE.sub(" ", t)
    t = norm_text(t)
    return f"{c}|{t}"


def fuzzy_key(company: str, title: str, location: str) -> str:
    c = _CORP.sub("", norm_text(company)).replace(" ", "")
    t = norm_text(title)
    loc = norm_text(location).split(" ")[0] if location else ""
    return hashlib.sha1(f"{c}|{t}|{loc}".encode()).hexdigest()[:16]
