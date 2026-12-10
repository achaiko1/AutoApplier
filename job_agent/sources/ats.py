"""Applicant tracking system board adapters (public, documented job-board APIs).

Each reads the editable company registry (data/companies.yaml) and lists every
open posting for each employer board. These are the employer's own postings,
so they are the preferred application target.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterator, Optional

from ..db import parse_iso
from ..http import html_to_text
from ..models import RawJob
from .base import Source, log, register


def _ms(ts: Optional[int]) -> Optional[datetime]:
    return datetime.fromtimestamp(ts / 1000, tz=timezone.utc) if ts else None


class _BoardSource(Source):
    kind = "ats"
    category = "ats"
    ats_name: str = ""

    def boards(self) -> list[dict]:
        return [c for c in self.ctx.store.companies().get(self.ats_name, []) or [] if c.get("enabled", True)]

    def fetch(self) -> Iterator[RawJob]:
        ok = bad = 0
        for b in self.boards():
            try:
                yield from self.fetch_board(b["slug"], b.get("name") or b["slug"])
                ok += 1
            except Exception as e:  # one bad board never stops the run
                bad += 1
                log.warning("%s board %s failed: %s", self.ats_name, b.get("slug"), e)
        self.ctx.stats[self.id] = {"boards_ok": ok, "boards_failed": bad}

    def fetch_board(self, slug: str, name: str) -> Iterator[RawJob]:  # pragma: no cover
        raise NotImplementedError


@register
class Greenhouse(_BoardSource):
    id = "greenhouse"
    name = "Greenhouse job boards"
    ats_name = "greenhouse"
    homepage = "https://developers.greenhouse.io/job-board.html"
    notes = "Public Job Board API (no key). first_published used as posting date."

    def fetch_board(self, slug: str, name: str) -> Iterator[RawJob]:
        data = self.ctx.http.get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true")
        for j in data.get("jobs", []):
            title = (j.get("title") or "").strip()
            if not self.ctx.title_filter(title):
                continue
            company = j.get("company_name") or name
            offices = [o.get("name") for o in j.get("offices") or [] if o.get("name")]
            loc = (j.get("location") or {}).get("name") or "; ".join(offices)
            meta = {m.get("name"): m.get("value") for m in j.get("metadata") or [] if m.get("name")}
            jid = str(j["id"])
            yield RawJob(
                source=self.id, source_job_id=f"{slug}:{jid}", company=company, title=title, location=loc,
                description=html_to_text(j.get("content")), url=j.get("absolute_url") or "",
                apply_url=f"https://job-boards.greenhouse.io/{slug}/jobs/{jid}",
                ats="greenhouse", ats_company=slug, ats_job_id=jid,
                posted_at=parse_iso(j.get("first_published")),
                employment_type=str(meta.get("Time Type") or meta.get("Employment Type") or "") or None,
                department=", ".join(d.get("name", "") for d in j.get("departments") or []) or None,
                extra={"offices": offices, "updated_at": j.get("updated_at")},
            )


@register
class Lever(_BoardSource):
    id = "lever"
    name = "Lever job boards"
    ats_name = "lever"
    homepage = "https://github.com/lever/postings-api"
    notes = "Public Postings API (no key). createdAt used as posting date."

    def fetch_board(self, slug: str, name: str) -> Iterator[RawJob]:
        data = self.ctx.http.get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
        for j in data:
            title = (j.get("text") or "").strip()
            if not self.ctx.title_filter(title):
                continue
            cat = j.get("categories") or {}
            locs = cat.get("allLocations") or ([cat["location"]] if cat.get("location") else [])
            desc = "\n\n".join(filter(None, [j.get("descriptionPlain"), *[
                f"{l.get('text')}\n{html_to_text(l.get('content'))}" for l in j.get("lists") or []],
                j.get("additionalPlain")]))
            sal = j.get("salaryRange") or {}
            yield RawJob(
                source=self.id, source_job_id=f"{slug}:{j['id']}", company=name, title=title,
                location="; ".join(locs), description=desc, url=j.get("hostedUrl") or "",
                apply_url=j.get("applyUrl") or f"https://jobs.lever.co/{slug}/{j['id']}/apply",
                ats="lever", ats_company=slug, ats_job_id=j["id"], posted_at=_ms(j.get("createdAt")),
                workplace_type=(j.get("workplaceType") or "").lower() or None,
                employment_type=cat.get("commitment"), department=cat.get("team"),
                salary=(f"{sal.get('currency','')} {sal.get('min')}-{sal.get('max')} {sal.get('interval','')}".strip()
                        if sal.get("min") else None),
                extra={"country": j.get("country")},
            )


@register
class Ashby(_BoardSource):
    id = "ashby"
    name = "Ashby job boards"
    ats_name = "ashby"
    homepage = "https://developers.ashbyhq.com/docs/public-job-posting-api"
    notes = "Public Job Posting API (no key). publishedAt used as posting date."

    def fetch_board(self, slug: str, name: str) -> Iterator[RawJob]:
        data = self.ctx.http.get_json(
            f"https://api.ashbyhq.com/posting-api/job-board/{slug}?includeCompensation=true")
        for j in data.get("jobs", []):
            if j.get("isListed") is False:
                continue
            title = (j.get("title") or "").strip()
            if not self.ctx.title_filter(title):
                continue
            locs = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
            comp = (j.get("compensation") or {}).get("compensationTierSummary")
            wt = (j.get("workplaceType") or "").lower() or ("remote" if j.get("isRemote") else None)
            yield RawJob(
                source=self.id, source_job_id=f"{slug}:{j['id']}", company=name, title=title,
                location="; ".join(l for l in locs if l), description=j.get("descriptionPlain") or "",
                url=j.get("jobUrl") or "", apply_url=j.get("applyUrl") or "",
                ats="ashby", ats_company=slug, ats_job_id=j["id"], posted_at=parse_iso(j.get("publishedAt")),
                workplace_type=wt, employment_type=j.get("employmentType"), salary=comp,
                department=j.get("department"),
            )


@register
class SmartRecruiters(_BoardSource):
    id = "smartrecruiters"
    name = "SmartRecruiters career sites"
    ats_name = "smartrecruiters"
    homepage = "https://developers.smartrecruiters.com/docs/posting-api"
    notes = "Public Posting API (no key). Descriptions fetched only for title-matched postings."

    def fetch_board(self, slug: str, name: str) -> Iterator[RawJob]:
        offset = 0
        while True:
            data = self.ctx.http.get_json(
                f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100&offset={offset}&country=us")
            content = data.get("content", [])
            for j in content:
                title = (j.get("name") or "").strip()
                if not self.ctx.title_filter(title):
                    continue
                loc = j.get("location") or {}
                desc = ""
                try:
                    d = self.ctx.http.get_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{j['id']}")
                    secs = (d.get("jobAd") or {}).get("sections") or {}
                    desc = "\n\n".join(html_to_text((secs.get(k) or {}).get("text")) for k in
                                       ("companyDescription", "jobDescription", "qualifications", "additionalInformation"))
                except Exception as e:
                    log.debug("smartrecruiters detail %s: %s", j.get("id"), e)
                wt = "remote" if loc.get("remote") else ("hybrid" if loc.get("hybrid") else None)
                yield RawJob(
                    source=self.id, source_job_id=f"{slug}:{j['id']}",
                    company=(j.get("company") or {}).get("name") or name, title=title,
                    location=", ".join(x for x in [loc.get("city"), loc.get("region"), (loc.get("country") or "").upper()] if x),
                    description=desc, url=f"https://jobs.smartrecruiters.com/{slug}/{j['id']}",
                    apply_url=f"https://jobs.smartrecruiters.com/{slug}/{j['id']}",
                    ats="smartrecruiters", ats_company=slug, ats_job_id=str(j["id"]),
                    posted_at=parse_iso(j.get("releasedDate")), workplace_type=wt,
                    employment_type=(j.get("typeOfEmployment") or {}).get("label"),
                    extra={"experience_level": (j.get("experienceLevel") or {}).get("id")},
                )
            offset += len(content)
            if not content or offset >= data.get("totalFound", 0) or offset >= 1000:
                break


@register
class Workable(_BoardSource):
    id = "workable"
    name = "Workable career pages"
    ats_name = "workable"
    homepage = "https://apply.workable.com"
    notes = "Public careers-page JSON used by apply.workable.com (no key)."

    def fetch_board(self, slug: str, name: str) -> Iterator[RawJob]:
        token = None
        for _ in range(20):
            body = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
            if token:
                body["token"] = token
            data = self.ctx.http.post_json(f"https://apply.workable.com/api/v3/accounts/{slug}/jobs", body)
            for j in data.get("results", []):
                title = (j.get("title") or "").strip()
                if not self.ctx.title_filter(title):
                    continue
                loc = j.get("location") or {}
                sc = j.get("shortcode")
                desc = ""
                try:
                    d = self.ctx.http.get_json(f"https://apply.workable.com/api/v2/accounts/{slug}/jobs/{sc}")
                    desc = "\n\n".join(html_to_text(d.get(k)) for k in ("description", "requirements", "benefits"))
                except Exception as e:
                    log.debug("workable detail %s: %s", sc, e)
                yield RawJob(
                    source=self.id, source_job_id=f"{slug}:{sc}", company=name, title=title,
                    location=", ".join(x for x in [loc.get("city"), loc.get("region"), loc.get("country")] if x),
                    description=desc, url=f"https://apply.workable.com/{slug}/j/{sc}/",
                    apply_url=f"https://apply.workable.com/{slug}/j/{sc}/apply/",
                    ats="workable", ats_company=slug, ats_job_id=sc, posted_at=parse_iso(j.get("published")),
                    workplace_type=(j.get("workplace") or ("remote" if j.get("remote") else None)),
                    employment_type=j.get("type"),
                )
            token = data.get("nextPage")
            if not token:
                break
