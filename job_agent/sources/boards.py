"""Job boards and curated new-grad lists.

Every listing is a discovery input: when it links an employer's ATS posting (Greenhouse, Lever, Ashby, ...),
the application goes there, and the employer's whole board joins the registry so it is scanned directly
from then on. Listings without an ATS link are resolved by the pipeline (employer page, registry, slug guess).
Only public APIs, feeds and open GitHub lists are used: no scraping of sites whose terms forbid it.
"""
from __future__ import annotations

import html
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Iterator, Optional
from xml.etree import ElementTree

from ..db import parse_iso
from ..http import html_to_text
from ..models import RawJob
from .base import Source, log, parse_ats_url, register
from .feeds import _attach_ats

_REGISTRY_ATS = ("greenhouse", "lever", "ashby", "smartrecruiters", "workday")  # boards the registry can scan by slug
_US_HINT = re.compile(r"united states|\busa?\b|\bu\.s\.|americas|north america|anywhere|worldwide|remote", re.I)
_LOC_ALIASES = {"nyc": "New York, NY", "sf": "San Francisco, CA", "la": "Los Angeles, CA", "dc": "Washington, DC"}
_PREFERRED = re.compile(r"new york|\bnyc\b|manhattan|brooklyn|jersey|hoboken|\bnj\b|remote", re.I)


def _age(s: str) -> Optional[datetime]:
    """'0d', '3d', '2mo', '1w', 'Dec 10' -> a timestamp."""
    s = (s or "").strip()
    now = datetime.now(timezone.utc)
    m = re.match(r"^(\d+)\s*(d|h|w|mo|m|y)\b", s, re.I)
    if m:
        n, u = int(m.group(1)), m.group(2).lower()
        days = {"h": n / 24, "d": n, "w": 7 * n, "mo": 30 * n, "m": 30 * n, "y": 365 * n}[u]
        return now - timedelta(days=days)
    try:
        d = datetime.strptime(f"{s} {now.year}", "%b %d %Y").replace(tzinfo=timezone.utc)
        return d if d <= now + timedelta(days=1) else d.replace(year=now.year - 1)
    except ValueError:
        return None


def _pick_location(raw: str) -> str:
    """One location to judge the posting by: the candidate's own area or remote when listed, else the first."""
    parts = [p.strip() for p in re.split(r"</?br\s*/?>|;|\n|\|", html.unescape(re.sub(
        r"<summary>.*?</summary>", "", raw or "", flags=re.S))) if p.strip()]
    parts = [re.sub(r"<[^>]+>", "", p).strip() for p in parts]
    parts = [_LOC_ALIASES.get(p.lower(), p) for p in parts if p]
    if not parts:
        return ""
    return next((p for p in parts if _PREFERRED.search(p)), parts[0])


def _cells_html(row: str) -> list[str]:
    return re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)


def _cells_md(row: str) -> list[str]:
    return [c.strip() for c in row.strip().strip("|").split("|")]


def _strip(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s or "")
    s = re.sub(r"\*\*|__|\[([^\]]*)\]\([^)]*\)", lambda m: m.group(1) or "", s)
    return html.unescape(s).replace("🔥", "").replace("🛂", "").replace("🇺🇸", "").replace("🎓", "").strip()


def parse_list(text: str) -> list[dict]:
    """Rows of a GitHub new-grad list (HTML or Markdown tables): company, title, location, links, age."""
    out, last_co = [], ""
    rows = re.findall(r"<tr>(.*?)</tr>", text, re.S)
    mode = "html"
    if not rows:
        mode = "md"
        rows = [ln for ln in text.splitlines() if ln.startswith("|") and not re.match(r"^\|\s*:?-{2,}", ln)]
    for row in rows:
        cells = _cells_html(row) if mode == "html" else _cells_md(row)
        if len(cells) < 4 or re.search(r"^\s*(company|<strong>company)", _strip(cells[0]), re.I):
            continue
        links = re.findall(r'href="([^"]+)"', row) + re.findall(r"\]\((https?://[^)\s]+)\)", row)
        if "🔒" in row and not any(parse_ats_url(u) for u in links):
            continue  # closed
        co = _strip(cells[0])
        if co in ("↳", ""):
            co = last_co
        last_co = co
        out.append({"company": co, "title": _strip(cells[1]), "location": _pick_location(cells[2]),
                    "links": [html.unescape(u) for u in links], "age": _strip(cells[-1])})
    return out


@register
class NewGradLists(Source):
    id = "newgrad_lists"
    name = "New-grad GitHub lists (SimplifyJobs, SpeedyApply, vanshb03, Jobright)"
    kind = "feed"
    category = "new grad"
    homepage = "https://github.com/SimplifyJobs/New-Grad-Positions"
    notes = ("Community-maintained new-grad lists that link straight to each employer's application page. "
             "Employers' ATS boards found here are added to the registry.")
    LISTS = [
        "https://raw.githubusercontent.com/SimplifyJobs/New-Grad-Positions/dev/README.md",
        "https://raw.githubusercontent.com/speedyapply/2026-SWE-College-Jobs/main/NEW_GRAD_USA.md",
        "https://raw.githubusercontent.com/speedyapply/2026-AI-College-Jobs/main/NEW_GRAD_USA.md",
        "https://raw.githubusercontent.com/vanshb03/New-Grad-2026/dev/README.md",
        "https://raw.githubusercontent.com/jobright-ai/2026-Software-Engineer-New-Grad/master/README.md",
        "https://raw.githubusercontent.com/jobright-ai/2026-Data-Analysis-New-Grad/master/README.md",
    ]

    def fetch(self) -> Iterator[RawJob]:
        for url in self.options.get("lists") or self.LISTS:
            try:
                text = self.ctx.http.get_text(url)
            except Exception as e:
                log.warning("new-grad list %s failed: %s", url.split("/")[4] if url.count("/") > 4 else url, e)
                continue
            for r in parse_list(text):
                if not r["title"] or not self.ctx.title_filter(r["title"]):
                    continue
                for u in r["links"]:
                    p = parse_ats_url(u)
                    if p and p[1] and p[0] in _REGISTRY_ATS:
                        self.ctx.on_ats_found(p[0], p[1], r["company"])
                others = [u for u in r["links"] if "simplify.jobs" not in u and "imgur" not in u]
                apply = next((u for u in others if parse_ats_url(u)), others[-1] if others else "")
                key = re.sub(r"[?#].*$", "", apply) or f"{r['company']}|{r['title']}|{r['location']}"
                yield _attach_ats(RawJob(
                    source=self.id, source_job_id=key[:200], company=r["company"], title=r["title"],
                    location=r["location"], url=apply or url, apply_url=apply, posted_at=_age(r["age"]),
                    workplace_type="remote" if re.search(r"remote", r["location"], re.I) else None,
                    extra={"list": url.split("/")[3]}), *r["links"])


@register
class Himalayas(Source):
    id = "himalayas"
    name = "Himalayas (remote jobs)"
    kind = "api"
    category = "remote"
    homepage = "https://himalayas.app/api"
    notes = "Public remote-jobs API; US-eligible listings only."

    def fetch(self) -> Iterator[RawJob]:
        pages = int(self.options.get("pages", 25))
        for i in range(pages):
            data = self.ctx.http.get_json("https://himalayas.app/jobs/api", params={"limit": 20, "offset": 20 * i})
            jobs = data.get("jobs") or []
            if not jobs:
                return
            for j in jobs:
                title = j.get("title") or ""
                locs = j.get("locationRestrictions") or []
                if not self.ctx.title_filter(title) or (locs and not any(_US_HINT.search(l) for l in locs)):
                    continue
                desc = html_to_text(j.get("description"))
                ts = j.get("pubDate")
                yield _attach_ats(RawJob(
                    source=self.id, source_job_id=(j.get("guid") or title)[:200], company=j.get("companyName") or "",
                    title=title, location="Remote (US)", description=desc, url=j.get("applicationLink") or "",
                    posted_at=datetime.fromtimestamp(int(ts), timezone.utc) if str(ts or "").isdigit() else None,
                    workplace_type="remote", employment_type=j.get("employmentType"),
                    extra={"seniority": j.get("seniority")}), j.get("description") or "")


@register
class WeWorkRemotely(Source):
    id = "weworkremotely"
    name = "We Work Remotely"
    kind = "feed"
    category = "remote"
    homepage = "https://weworkremotely.com/remote-job-rss-feed"
    notes = "Public RSS feeds for programming categories."
    FEEDS = ["remote-programming-jobs", "remote-back-end-programming-jobs", "remote-full-stack-programming-jobs",
             "remote-front-end-programming-jobs", "remote-devops-sysadmin-jobs"]

    def fetch(self) -> Iterator[RawJob]:
        seen = set()
        for cat in self.options.get("feeds") or self.FEEDS:
            try:
                xml = self.ctx.http.get_text(f"https://weworkremotely.com/categories/{cat}.rss")
                root = ElementTree.fromstring(xml.encode("utf-8"))
            except Exception as e:
                log.warning("We Work Remotely %s failed: %s", cat, e)
                continue
            for it in root.iter("item"):
                link = (it.findtext("link") or "").strip()
                raw_title = it.findtext("title") or ""
                co, _, title = raw_title.partition(":")
                title = title.strip() or raw_title
                region = it.findtext("region") or ""
                if link in seen or not self.ctx.title_filter(title) or (region and not _US_HINT.search(region)):
                    continue
                seen.add(link)
                desc_html = it.findtext("description") or ""
                yield _attach_ats(RawJob(
                    source=self.id, source_job_id=link[:200], company=co.strip(), title=title,
                    location="Remote (US)", description=html_to_text(desc_html), url=link,
                    posted_at=_rfc822(it.findtext("pubDate")), workplace_type="remote"), desc_html)


def _rfc822(s: Optional[str]) -> Optional[datetime]:
    from email.utils import parsedate_to_datetime
    try:
        return parsedate_to_datetime(s) if s else None
    except (TypeError, ValueError):
        return None


@register
class WorkingNomads(Source):
    id = "workingnomads"
    name = "Working Nomads"
    kind = "api"
    category = "remote"
    homepage = "https://www.workingnomads.com/api/exposed_jobs/"
    notes = "Public JSON feed of recent remote jobs."

    def fetch(self) -> Iterator[RawJob]:
        for j in self.ctx.http.get_json("https://www.workingnomads.com/api/exposed_jobs/") or []:
            title, loc = j.get("title") or "", j.get("location") or ""
            if not self.ctx.title_filter(title) or (loc and not _US_HINT.search(loc)):
                continue
            yield _attach_ats(RawJob(
                source=self.id, source_job_id=(j.get("url") or title)[:200], company=j.get("company_name") or "",
                title=title, location="Remote (US)", description=html_to_text(j.get("description")),
                url=j.get("url") or "", posted_at=parse_iso(j.get("pub_date")), workplace_type="remote"),
                j.get("description") or "")


@register
class TheMuse(Source):
    id = "themuse"
    name = "The Muse"
    kind = "api"
    category = "general"
    homepage = "https://www.themuse.com/developers/api/v2"
    notes = "Public jobs API (no key needed at low volume): entry-level software, data and IT roles in NYC and remote."

    def fetch(self) -> Iterator[RawJob]:
        cats = ["Software Engineering", "Data and Analytics", "Data Science", "IT"]
        locs = ["New York, NY", "Jersey City, NJ", "Hoboken, NJ", "Flexible / Remote"]
        params = [("level", "Entry Level"), *[("category", c) for c in cats], *[("location", l) for l in locs]]
        key = os.environ.get("THEMUSE_API_KEY")
        variants = [params, [("level", "Entry Level"), ("category", "Software Engineering")]]
        for page in range(1, int(self.options.get("pages", 10)) + 1):
            data = None
            for base in variants:
                q = base + [("page", str(page))] + ([("api_key", key)] if key else [])
                try:
                    data = self.ctx.http.get_json("https://www.themuse.com/api/public/jobs", params=q)
                    variants = [base]  # keep the form the API accepted
                    break
                except Exception as e:
                    if "404" not in str(e):
                        raise
            if data is None:
                log.info("The Muse returned no results page %d (404); skipping until the next scan", page)
                return
            for j in data.get("results") or []:
                title = j.get("name") or ""
                if not self.ctx.title_filter(title):
                    continue
                places = [l.get("name", "") for l in j.get("locations") or []]
                loc = next((l for l in places if _PREFERRED.search(l)), places[0] if places else "")
                body = j.get("contents") or ""
                yield _attach_ats(RawJob(
                    source=self.id, source_job_id=str(j.get("id")), company=(j.get("company") or {}).get("name", ""),
                    title=title, location=loc, description=html_to_text(body),
                    url=(j.get("refs") or {}).get("landing_page", ""), posted_at=parse_iso(j.get("publication_date")),
                    workplace_type="remote" if re.search(r"flexible|remote", loc, re.I) else None), body)
            if page >= int(data.get("page_count") or 0):
                return


@register
class Jobicy(Source):
    id = "jobicy"
    name = "Jobicy (remote jobs)"
    kind = "api"
    category = "remote"
    homepage = "https://jobicy.com/jobs-rss-feed"
    notes = "Public remote-jobs API, US-eligible engineering roles."

    def fetch(self) -> Iterator[RawJob]:
        data = self.ctx.http.get_json("https://jobicy.com/api/v2/remote-jobs",
                                      params={"count": 100, "geo": "usa", "industry": "engineering"})
        for j in data.get("jobs") or []:
            title = html.unescape(j.get("jobTitle") or "")
            if not self.ctx.title_filter(title):
                continue
            body = j.get("jobDescription") or ""
            yield _attach_ats(RawJob(
                source=self.id, source_job_id=str(j.get("id")), company=j.get("companyName") or "", title=title,
                location="Remote (US)", description=html_to_text(body), url=j.get("url") or "",
                posted_at=parse_iso(j.get("pubDate")), workplace_type="remote", employment_type=str(j.get("jobType"))),
                body)


@register
class Arbeitnow(Source):
    id = "arbeitnow"
    name = "Arbeitnow"
    kind = "api"
    category = "general"
    homepage = "https://www.arbeitnow.com/api/job-board-api"
    notes = "Free public job-board API (remote and on-site; the location filter keeps only your areas)."

    def fetch(self) -> Iterator[RawJob]:
        for page in range(1, int(self.options.get("max_pages", 5)) + 1):
            data = self.ctx.http.get_json("https://www.arbeitnow.com/api/job-board-api", params={"page": page})
            jobs = data.get("data") or []
            for j in jobs:
                title = html.unescape(j.get("title") or "")
                if not self.ctx.title_filter(title):
                    continue
                body = j.get("description") or ""
                remote = bool(j.get("remote"))
                ts = j.get("created_at")
                yield _attach_ats(RawJob(
                    source=self.id, source_job_id=str(j.get("slug") or j.get("url")), company=j.get("company_name") or "",
                    title=title, location=j.get("location") or ("Remote" if remote else ""),
                    description=html_to_text(body), url=j.get("url") or "",
                    posted_at=datetime.fromtimestamp(ts, tz=timezone.utc) if isinstance(ts, (int, float)) else None,
                    workplace_type="remote" if remote else None), body)
            if not (data.get("links") or {}).get("next"):
                return


@register
class Jooble(Source):
    id = "jooble"
    name = "Jooble (aggregates thousands of job sites)"
    kind = "api"
    category = "general"
    homepage = "https://jooble.org/api/about"
    requires_env = ("JOOBLE_API_KEY",)
    min_interval_minutes = 120
    DAILY_CAP = 98  # free tier: 100 calls a day; the user wants it used in full (2 spare so it never errors)
    PER_RUN = 9  # 12 runs a day x 9 = 108 > cap, so the whole allowance gets used
    notes = ("Free API key from jooble.org/api/about (100 calls/day; uses up to 98). Searches entry-level software "
             "roles in NYC first, then NJ and remote, rotating through the searches.")
    QUERIES = ["junior software engineer", "entry level software engineer", "new grad software engineer",
               "associate software engineer", "junior developer", "data engineer entry level",
               "machine learning engineer entry level"]
    PLACES = ["New York, NY", "Jersey City, NJ", "Remote"]

    def fetch(self) -> Iterator[RawJob]:
        from ..usage import api_take, rotate
        key = os.environ["JOOBLE_API_KEY"]
        queries = self.options.get("queries") or self.QUERIES
        # New York searches first: two of every three calls go to NYC
        combos = [(q, "New York, NY") for q in queries] + [(q, pl) for pl in self.PLACES[1:] for q in queries]
        nyc, rest = combos[:len(queries)], combos[len(queries):]
        picks = rotate("jooble_nyc", nyc, (self.PER_RUN * 2 + 2) // 3) + rotate("jooble_rest", rest, self.PER_RUN // 3)
        for q, place in picks:
            if not api_take("jooble", int(self.options.get("daily_cap", self.DAILY_CAP))):
                log.info("Jooble: today's call allowance is used")
                return
            if True:
                data = self.ctx.http.post_json(f"https://jooble.org/api/{key}",
                                               json={"keywords": q, "location": place, "page": "1"})
                for j in data.get("jobs") or []:
                    title = html_to_text(j.get("title") or "")
                    if not self.ctx.title_filter(title):
                        continue
                    yield _attach_ats(RawJob(
                        source=self.id, source_job_id=str(j.get("id") or j.get("link"))[:200],
                        company=j.get("company") or "", title=title, location=j.get("location") or place,
                        description=html_to_text(j.get("snippet")), url=j.get("link") or "",
                        posted_at=parse_iso(j.get("updated")), employment_type=j.get("type"),
                        workplace_type="remote" if place == "Remote" else None), j.get("link") or "")
