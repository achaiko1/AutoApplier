"""Applicant tracking system board adapters (public, documented job-board APIs).

Each reads the editable company registry (data/companies.yaml) and lists every
open posting for each employer board. These are the employer's own postings,
so they are the preferred application target.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Iterator, Optional

from ..db import parse_iso
from .. import usage
from ..http import RateLimited, html_to_text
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

    COOLDOWN_HOURS = 3
    own_host = False  # True when every board has its own host (Workday), so a 429 is about that board alone

    def _cooldowns(self) -> dict:
        try:
            return dict(usage.get_value("board_cooldown", {}) or {})
        except Exception:
            return {}

    def _cool(self, slug: str) -> None:
        cd = self._cooldowns()
        now = datetime.now(timezone.utc)
        cd = {k: v for k, v in cd.items() if (parse_iso(v) or now) > now}  # forget expired entries
        cd[f"{self.ats_name}:{slug}"] = (now + timedelta(hours=self.COOLDOWN_HOURS)).isoformat()
        try:
            usage.set_value("board_cooldown", cd)
        except Exception:
            pass

    max_minutes: float = 0  # time budget for one run (0 = none); the next run resumes where this one stopped

    def fetch(self) -> Iterator[RawJob]:
        import time as _t
        ok = bad = limited = cooled = 0
        cd, now = self._cooldowns(), datetime.now(timezone.utc)
        boards = list(self.boards())
        budget = float(self.options.get("max_minutes", self.max_minutes) or 0)
        start_at = 0
        if budget and boards:
            try:
                start_at = int((usage.get_value("board_offset", {}) or {}).get(self.ats_name, 0)) % len(boards)
            except Exception:
                start_at = 0
            boards = boards[start_at:] + boards[:start_at]
        t0 = _t.monotonic()
        done = 0
        for b in boards:
            if budget and _t.monotonic() - t0 > budget * 60:
                break  # out of time: the next run starts at the first board not reached
            done += 1
            until = parse_iso(cd.get(f"{self.ats_name}:{b['slug']}"))
            if until and until > now:
                cooled += 1  # it rate limited us recently: give it a rest, check the others
                continue
            try:
                yield from self.fetch_board(b["slug"], b.get("name") or b["slug"])
                ok += 1
            except RateLimited as e:
                limited += 1
                if e.cooling or not self.own_host:  # shared API (one host for every company): skip it this run only
                    continue
                log.info("%s board %s is rate limiting; skipping it for %dh", self.ats_name, b.get("slug"),
                         self.COOLDOWN_HOURS)
                self._cool(b["slug"])
            except Exception as e:  # one bad board never stops the run
                bad += 1
                log.warning("%s board %s failed: %s", self.ats_name, b.get("slug"), e)
                code = getattr(getattr(e, "response", None), "status_code", None)
                if code in (400, 404, 410, 422):  # the board no longer exists / wrong name: stop polling it
                    self._disable(b["slug"], f"disabled automatically: HTTP {code}")
        if budget and boards:
            try:
                off = dict(usage.get_value("board_offset", {}) or {})
                off[self.ats_name] = (start_at + done) % len(boards)
                usage.set_value("board_offset", off)
            except Exception:
                pass
        self.ctx.stats[self.id] = {"boards_ok": ok, "boards_failed": bad, "rate_limited": limited,
                                   "cooling_down": cooled, **({"boards_reached": done} if budget else {})}

    def _disable(self, slug: str, note: str) -> None:
        try:
            data = self.ctx.store.companies()
            for c in data.get(self.ats_name, []) or []:
                if c.get("slug") == slug:
                    c["enabled"], c["note"] = False, note
            self.ctx.store.save_companies(data)
        except Exception:
            pass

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


_POSTED = re.compile(r"posted (today|yesterday|(\d+)\+? days? ago)", re.I)


def _workday_posted(text: str) -> Optional[datetime]:
    """'Posted Today' / 'Posted Yesterday' / 'Posted 3 Days Ago' / 'Posted 30+ Days Ago' -> date."""
    m = _POSTED.search(text or "")
    if not m:
        return None
    now = datetime.now(timezone.utc)
    if m.group(1).lower() == "today":
        return now
    if m.group(1).lower() == "yesterday":
        return now - timedelta(days=1)
    return now - timedelta(days=int(m.group(2)))


def _workday_challenged(ctx) -> bool:
    """True while Workday is resting after its Security Check showed to the browsers (see Pipeline)."""
    try:
        until = usage.get_value("workday_rest_until", "") or ""
        return bool(until) and until > datetime.now(timezone.utc).isoformat()
    except Exception:
        return False


def workday_parts(slug: str) -> tuple[str, str, str]:
    """Registry slug 'tenant/wd5/Site' -> (tenant, 'wd5', 'Site')."""
    tenant, wd, site = slug.split("/", 2)
    return tenant, wd, site


@register
class Workday(_BoardSource):
    id = "workday"
    # a full Workday pass takes about 30 minutes (one host per board, many rate-limit) and no Workday application
    # has got through Cloudflare yet: scan it every 3 hours, after the fast boards (2026-12-16)
    # Workday's Cloudflare started showing its Security Check to the candidate's connection after heavy scans
    # (2026-12-14 onward): scan every 6 hours, fewer searches and pages, all Workday hosts in one slow lane
    min_interval_minutes = 360
    max_minutes = 12  # then stop; the next run picks up from the next board
    name = "Workday career sites"
    ats_name = "workday"
    own_host = True
    homepage = "https://www.workday.com"
    notes = ("The JSON the employer's own Workday career site uses (no key). Registry slug: tenant/wdN/Site, "
             "e.g. salesforce/wd12/External_Career_Site. Applying needs a candidate account, which the app creates "
             "and saves under Logins.")

    def fetch_board(self, slug: str, name: str) -> Iterator[RawJob]:
        tenant, wd, site = workday_parts(slug)
        host = f"https://{tenant}.{wd}.myworkdayjobs.com"
        api = f"{host}/wday/cxs/{tenant}/{site}"
        max_age = int(self.options.get("max_age_days", getattr(self.ctx, "max_age_days", 365) or 365))
        seen: set[str] = set()
        # a posting read in full in the last 20 hours is not read again: with 300+ career sites, re-reading
        # every posting each scan would make one scan take longer than the time between scans
        fresh = self._detail_seen()
        now_ts = datetime.now(timezone.utc).timestamp()
        if self.ctx.store is not None and _workday_challenged(self.ctx):
            return  # the site is showing its Security Check to this connection: leave it alone for a day
        for q in self.options.get("queries", ["software", "engineer"]):
            for page in range(int(self.options.get("max_pages", 3))):
                data = self.ctx.http.post_json(f"{api}/jobs", {"appliedFacets": {}, "limit": 20, "offset": page * 20,
                                                                "searchText": q})
                posts = data.get("jobPostings", []) or []
                stale = 0
                for j in posts:
                    path = j.get("externalPath") or ""
                    title = (j.get("title") or "").strip()
                    if not path or path in seen:
                        continue
                    seen.add(path)
                    posted = _workday_posted(j.get("postedOn", ""))
                    if posted and (datetime.now(timezone.utc) - posted).days > max_age:
                        stale += 1
                        continue
                    if not self.ctx.title_filter(title):
                        continue
                    if now_ts - fresh.get(f"{slug}{path}", 0) < 20 * 3600:
                        continue
                    try:
                        d = self.ctx.http.get_json(f"{api}{path}").get("jobPostingInfo", {})
                        fresh[f"{slug}{path}"] = now_ts
                    except RateLimited:
                        raise
                    except Exception as e:
                        log.debug("workday detail %s: %s", path, e)
                        continue
                    if d.get("canApply") is False:
                        continue
                    locs = [d.get("location")] + list(d.get("additionalLocations") or [])
                    jid = d.get("jobReqId") or path.rsplit("_", 1)[-1]
                    url = d.get("externalUrl") or f"{host}/{site}{path}"
                    remote = (d.get("remoteType") or "").lower()
                    yield RawJob(
                        source=self.id, source_job_id=f"{slug}:{jid}", company=name, title=title,
                        location="; ".join(x for x in locs if x), description=html_to_text(d.get("jobDescription")),
                        url=url, apply_url=url, ats="workday", ats_company=slug, ats_job_id=str(jid),
                        posted_at=parse_iso(d.get("startDate")) or posted,
                        workplace_type="remote" if "remote" in remote else ("hybrid" if "flex" in remote or "hybrid" in remote else None),
                        employment_type=d.get("timeType"),
                        extra={"remote_type": d.get("remoteType"), "country": (d.get("country") or {}).get("descriptor")},
                    )
                if len(posts) < 20 or stale >= 15:  # results are newest first
                    break

    def fetch(self) -> Iterator[RawJob]:
        try:
            yield from super().fetch()
        finally:
            self._detail_save()

    def _detail_seen(self) -> dict:
        if getattr(self, "_seen", None) is None:
            try:
                self._seen = dict(usage.get_value("workday_detail_seen", {}) or {})
            except Exception:
                self._seen = {}
        return self._seen

    def _detail_save(self) -> None:
        fresh = getattr(self, "_seen", None)
        if not fresh:
            return
        cut = datetime.now(timezone.utc).timestamp() - 3 * 86400
        try:
            usage.set_value("workday_detail_seen", {k: v for k, v in fresh.items() if v >= cut})
        except Exception:
            pass
