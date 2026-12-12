"""Open job feeds and keyed search APIs.

Listings from these boards are discovery inputs. The pipeline resolves each to
the employer's own ATS posting when possible, and applies there.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Iterator

from ..db import parse_iso
from ..http import html_to_text
from ..models import RawJob
from .base import Source, find_ats_urls, log, parse_ats_url, register


def _attach_ats(job: RawJob, *texts: str) -> RawJob:
    """If the listing links an employer ATS posting, record it as the application target."""
    for t in (job.apply_url, job.url, *texts):
        for u in ([t] if t and t.startswith("http") else find_ats_urls(t or "")):
            p = parse_ats_url(u)
            if p and p[1]:
                job.ats, job.ats_company, job.ats_job_id = p
                job.apply_url = u
                return job
    return job


@register
class RemoteOK(Source):
    id = "remoteok"
    name = "Remote OK"
    kind = "feed"
    category = "remote"
    homepage = "https://remoteok.com/api"
    notes = "Public JSON API. Terms require attribution link back to Remote OK (kept in tracker)."

    def fetch(self) -> Iterator[RawJob]:
        data = self.ctx.http.get_json("https://remoteok.com/api", headers={"User-Agent": "Mozilla/5.0 job-agent"})
        for j in data[1:]:
            title = j.get("position") or ""
            if not j.get("id") or not self.ctx.title_filter(title):
                continue
            desc = html_to_text(j.get("description"))
            sal = f"${j['salary_min']}-{j['salary_max']}" if j.get("salary_max") else None
            yield _attach_ats(RawJob(
                source=self.id, source_job_id=str(j["id"]), company=j.get("company") or "", title=title,
                location=j.get("location") or "Remote", description=desc, url=j.get("url") or "",
                apply_url="", posted_at=parse_iso(j.get("date")), workplace_type="remote", salary=sal,
                extra={"tags": j.get("tags"), "attribution": "Remote OK"}), j.get("description") or "")


@register
class Remotive(Source):
    id = "remotive"
    name = "Remotive"
    kind = "feed"
    category = "remote"
    homepage = "https://remotive.com/api-documentation"
    notes = "Public API, max ~4 calls/day, listings delayed 24h, attribution required."
    min_interval_minutes = 360

    def fetch(self) -> Iterator[RawJob]:
        cats = self.options.get("categories", ["software-dev", "data", "devops"])
        for cat in cats:
            data = self.ctx.http.get_json(f"https://remotive.com/api/remote-jobs?category={cat}")
            for j in data.get("jobs", []):
                title = j.get("title") or ""
                if not self.ctx.title_filter(title):
                    continue
                yield _attach_ats(RawJob(
                    source=self.id, source_job_id=str(j["id"]), company=j.get("company_name") or "", title=title,
                    location=f"Remote ({j.get('candidate_required_location') or 'unspecified'})",
                    description=html_to_text(j.get("description")), url=j.get("url") or "",
                    posted_at=parse_iso(j.get("publication_date")), workplace_type="remote",
                    employment_type=j.get("job_type"), salary=j.get("salary") or None,
                    extra={"attribution": "Remotive"}), j.get("description") or "")


_HN_HEADER = re.compile(r"\s*\|\s*")


@register
class HackerNewsWhoIsHiring(Source):
    id = "hn_whoishiring"
    name = "Hacker News: Who Is Hiring"
    kind = "feed"
    category = "tech"
    homepage = "https://news.ycombinator.com/submitted?id=whoishiring"
    notes = "Monthly thread via the public Algolia HN API. ATS links in comments are added to the employer registry."

    def fetch(self) -> Iterator[RawJob]:
        hits = self.ctx.http.get_json(
            "https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&hitsPerPage=10")["hits"]
        story = next((h for h in hits if "who is hiring" in (h.get("title") or "").lower()), None)
        if not story:
            return
        tree = self.ctx.http.get_json(f"https://hn.algolia.com/api/v1/items/{story['objectID']}")
        for c in tree.get("children", []):
            raw = c.get("text") or ""
            if not raw or c.get("author") in (None, "whoishiring"):
                continue
            text = html_to_text(raw)
            first = text.split("\n", 1)[0]
            parts = [p.strip() for p in _HN_HEADER.split(first) if p.strip()]
            if len(parts) < 2:
                continue
            company = re.sub(r"\(.*?\)", "", parts[0]).strip()[:80]
            role_part = next((p for p in parts[1:] if re.search(
                r"engineer|developer|swe|programmer|scientist|devops|sre|ml|ai\b", p, re.I)), "")
            loc_part = next((p for p in parts[1:] if re.search(
                r"remote|onsite|on-site|hybrid|nyc|new york|,\s*[A-Z]{2}\b|san francisco|london", p, re.I)), "")
            hrefs = re.findall(r'href="([^"]+)"', raw)
            for u in hrefs:  # grow the employer registry from linked ATS boards
                p = parse_ats_url(u.replace("&#x2F;", "/"))
                if p and p[1]:
                    self.ctx.on_ats_found(p[0], p[1], company)
            titles = [t.strip() for t in re.split(r",|/| and |;", role_part) if t.strip()] or [role_part or "Software Engineer"]
            for i, t in enumerate(titles[:6]):
                if not self.ctx.title_filter(t):
                    continue
                wt = "remote" if re.search(r"\bremote\b", first, re.I) else (
                    "hybrid" if re.search(r"hybrid", first, re.I) else None)
                job = RawJob(
                    source=self.id, source_job_id=f"{c['id']}:{i}", company=company, title=t, location=loc_part,
                    description=text, url=f"https://news.ycombinator.com/item?id={c['id']}",
                    posted_at=parse_iso(c.get("created_at")), workplace_type=wt,
                    recruiter_contact=_public_email(text))
                yield _attach_ats(job, *[h.replace("&#x2F;", "/") for h in hrefs])


def _public_email(text: str) -> str | None:
    m = re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text or "")
    return m.group(0) if m else None


@register
class USAJobs(Source):
    id = "usajobs"
    name = "USAJOBS"
    kind = "api"
    category = "general"
    homepage = "https://developer.usajobs.gov"
    requires_env = ("USAJOBS_API_KEY", "USAJOBS_USER_AGENT_EMAIL")
    notes = "Official API (free key). Federal applications require a login.gov account: discovery only."

    def fetch(self) -> Iterator[RawJob]:
        headers = {"Host": "data.usajobs.gov", "User-Agent": os.environ["USAJOBS_USER_AGENT_EMAIL"],
                   "Authorization-Key": os.environ["USAJOBS_API_KEY"]}
        for kw in self.options.get("keywords", ["software engineer", "software developer", "data engineer",
                                                "IT specialist applications software"]):
            for loc in self.options.get("locations", ["New York, New York", "New Jersey", ""]):
                url = f"https://data.usajobs.gov/api/search?Keyword={kw}&ResultsPerPage=250&DatePosted=14"
                if loc:
                    url += f"&LocationName={loc}"
                data = self.ctx.http.get_json(url, headers=headers)
                for item in data.get("SearchResult", {}).get("SearchResultItems", []):
                    d = item.get("MatchedObjectDescriptor", {})
                    title = d.get("PositionTitle", "")
                    if not self.ctx.title_filter(title):
                        continue
                    rem = d.get("PositionRemuneration") or [{}]
                    yield RawJob(
                        source=self.id, source_job_id=str(item.get("MatchedObjectId")),
                        company=d.get("OrganizationName", ""), title=title,
                        location="; ".join(l.get("LocationName", "") for l in d.get("PositionLocation", [])),
                        description=(d.get("UserArea", {}).get("Details", {}).get("JobSummary") or "")
                        + "\n" + (d.get("QualificationSummary") or ""),
                        url=d.get("PositionURI", ""), apply_url=(d.get("ApplyURI") or [""])[0],
                        posted_at=parse_iso(d.get("PublicationStartDate")),
                        salary=f"${rem[0].get('MinimumRange')}-{rem[0].get('MaximumRange')}" if rem[0] else None,
                        extra={"application_close": d.get("ApplicationCloseDate"), "requires_account": True})


@register
class Adzuna(Source):
    id = "adzuna"
    name = "Adzuna"
    kind = "api"
    category = "general"
    homepage = "https://developer.adzuna.com"
    requires_env = ("ADZUNA_APP_ID", "ADZUNA_APP_KEY")
    notes = ("Official search API (free key; free tier about 250 calls/day and 2,500/month, so it uses at most 75 a "
             "day). Redirect links resolved to employer ATS when possible.")
    min_interval_minutes = 120
    DAILY_CAP = 75
    PER_RUN = 7

    def fetch(self) -> Iterator[RawJob]:
        from ..usage import api_take, rotate
        aid, key = os.environ["ADZUNA_APP_ID"], os.environ["ADZUNA_APP_KEY"]
        queries = self.options.get("queries", ["software engineer", "software developer", "junior developer",
                                               "machine learning engineer", "data engineer", "quantitative developer"])
        wheres = self.options.get("where", ["New York", "New Jersey"])
        combos = [(q, w) for w in wheres for q in queries]  # New York searches first
        for q, where in rotate("adzuna", combos, self.PER_RUN):
            if True:
                for page in (1, 2):
                    if not api_take("adzuna", int(self.options.get("daily_cap", self.DAILY_CAP))):
                        log.info("Adzuna: today's call allowance is used")
                        return
                    data = self.ctx.http.get_json(
                        "https://api.adzuna.com/v1/api/jobs/us/search/%d" % page,
                        params={"app_id": aid, "app_key": key, "what": q, "where": where, "max_days_old": 7,
                                "results_per_page": 50, "sort_by": "date", "content-type": "application/json"})
                    res = data.get("results", [])
                    for j in res:
                        title = j.get("title", "")
                        if not self.ctx.title_filter(title):
                            continue
                        smin, smax = j.get("salary_min"), j.get("salary_max")
                        yield RawJob(
                            source=self.id, source_job_id=str(j["id"]),
                            company=(j.get("company") or {}).get("display_name", ""), title=html_to_text(title),
                            location=(j.get("location") or {}).get("display_name", ""),
                            description=j.get("description", ""), url=j.get("redirect_url", ""),
                            posted_at=parse_iso(j.get("created")),
                            employment_type=j.get("contract_time"),
                            salary=f"${int(smin)}-{int(smax)}" if smin and smax else None,
                            extra={"lat": j.get("latitude"), "lon": j.get("longitude")})
                    if len(res) < 50:
                        break


_ATOM = "{http://www.w3.org/2005/Atom}"


def reddit_ats_links(xml: str) -> list[tuple[str, str]]:
    """(post title, ATS link) pairs from a Reddit Atom feed. Post bodies come HTML-escaped inside <content>."""
    import html as _html
    from xml.etree import ElementTree
    try:
        root = ElementTree.fromstring(xml.encode("utf-8"))
    except Exception:
        return []
    out = []
    for e in root.iter(_ATOM + "entry"):
        title = (e.findtext(_ATOM + "title") or "").strip()
        body = _html.unescape(e.findtext(_ATOM + "content") or "")
        for u in find_ats_urls(body.replace("&amp;", "&")):
            out.append((title, u))
    return out


@register
class RedditHiring(Source):
    id = "reddit_hiring"
    name = "Reddit hiring threads"
    kind = "feed"
    category = "tech"
    homepage = "https://www.reddit.com/r/csMajors"
    notes = ("Public RSS of new-grad / hiring posts in career subreddits. Employer job-board links found in posts "
             "are added to the employer registry, so their postings get scanned and matched like any other board. "
             "Blind is not read: it needs a login.")
    min_interval_minutes = 180
    SUBS = ["csMajors", "cscareerquestions", "NYCjobs", "newgrad", "remotejs", "cscareerquestionsEU"]
    QUERY = "greenhouse OR lever OR ashby OR workday OR \"new grad\" OR hiring OR referral"

    def fetch(self) -> Iterator[RawJob]:
        from urllib.parse import quote
        headers = {"User-Agent": "job-agent/1.0 (personal job search; reads public RSS a few times a day)"}
        seen: set[str] = set()
        for sub in self.options.get("subreddits") or self.SUBS:
            url = (f"https://www.reddit.com/r/{sub}/search.rss?q={quote(self.QUERY)}&restrict_sr=1&sort=new&t=month"
                   f"&limit=100")
            try:
                xml = self.ctx.http.get_text(url, headers=headers)
            except Exception as e:
                log.warning("Reddit r/%s failed: %s", sub, e)
                continue
            for title, u in reddit_ats_links(xml):
                p = parse_ats_url(u)
                if not p or not p[1] or (p[0], p[1]) in seen:
                    continue
                seen.add((p[0], p[1]))
                name = p[1].split("/")[0].replace("-", " ").title()
                self.ctx.on_ats_found(p[0], p[1], name)
        return
        yield  # a generator: postings come from the boards it registers
