"""Resolve a listing found on an aggregator to the employer's own ATS posting.

Order: an ATS link already in the listing -> the employer page the listing
links to (scanned for ATS links/redirects) -> the employer registry -> board
slugs guessed from the company name (verified against the public ATS APIs).
Newly found boards are added to the registry so future scans cover them directly.
"""
from __future__ import annotations

import re
import time
from typing import Optional

from .config import ConfigStore
from .http import Http
from .models import norm_text
from .sources.base import find_ats_urls, log, parse_ats_url

_SUFFIX = re.compile(r"\b(inc|llc|ltd|corp|corporation|co|company|the|group|holdings|technologies|labs|hq|usa|us)\b")


def slug_candidates(company: str) -> list[str]:
    base = _SUFFIX.sub(" ", norm_text(company)).strip()
    words = base.split()
    if not words:
        return []
    c = ["".join(words), "-".join(words)]
    if len(words) > 2:
        c.append("".join(words[:2]))
    out = []
    for s in c:
        if s and s not in out and len(s) > 1:
            out.append(s)
    return out[:4]


def title_similarity(a: str, b: str) -> float:
    ta, tb = set(norm_text(a).split()), set(norm_text(b).split())
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


class Resolver:
    def __init__(self, http: Http, store: ConfigStore, probe_unknown: bool = True):
        self.http = http
        self.store = store
        self.probe_unknown = probe_unknown
        self._boards: dict[tuple[str, str], list[dict]] = {}
        self._negative: dict[str, float] = {}

    # -------------------------------------------------- board listings (cached per process run)
    def board_jobs(self, ats: str, slug: str) -> list[dict]:
        key = (ats, slug.lower())
        if key in self._boards:
            return self._boards[key]
        jobs: list[dict] = []
        try:
            if ats == "greenhouse":
                d = self.http.get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
                jobs = [{"id": str(j["id"]), "title": j["title"], "location": (j.get("location") or {}).get("name", ""),
                         "url": f"https://job-boards.greenhouse.io/{slug}/jobs/{j['id']}"} for j in d.get("jobs", [])]
            elif ats == "lever":
                d = self.http.get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
                jobs = [{"id": j["id"], "title": j["text"], "location": (j.get("categories") or {}).get("location", ""),
                         "url": j.get("applyUrl") or j.get("hostedUrl")} for j in d]
            elif ats == "ashby":
                d = self.http.get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
                jobs = [{"id": j["id"], "title": j["title"], "location": j.get("location", ""),
                         "url": j.get("applyUrl") or j.get("jobUrl")} for j in d.get("jobs", [])]
            elif ats == "workday":
                jobs = self._workday_jobs(slug, "software")
        except Exception as e:
            log.debug("board %s/%s unavailable: %s", ats, slug, e)
            jobs = []
        self._boards[key] = jobs
        return jobs

    def _workday_jobs(self, slug: str, text: str) -> list[dict]:
        """Postings on an employer's Workday career site that match a search (the site's own JSON)."""
        tenant, wd, site = slug.split("/", 2)
        host = f"https://{tenant}.{wd}.myworkdayjobs.com"
        d = self.http.post_json(f"{host}/wday/cxs/{tenant}/{site}/jobs",
                                {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": text}, retries=1)
        out = []
        for j in d.get("jobPostings", []) or []:
            path = j.get("externalPath") or ""
            if path:
                out.append({"id": path.rsplit("_", 1)[-1], "title": j.get("title") or "",
                            "location": j.get("locationsText") or "", "url": f"{host}/{site}{path}"})
        return out

    def find_title(self, ats: str, slug: str, title: str) -> Optional[tuple[str, str, str, str]]:
        """The same role on one employer board: (ats, slug, job_id, apply_url) or None. Workday sites are
        searched by the title itself (their lists are too long to read whole)."""
        if ats == "workday":
            key = (ats, f"{slug.lower()}|{norm_text(title)}")
            if key not in self._boards:
                try:
                    self._boards[key] = self._workday_jobs(slug, title)
                except Exception as e:
                    log.debug("workday %s search failed: %s", slug, e)
                    self._boards[key] = []
            best = max(self._boards[key], key=lambda j: title_similarity(title, j["title"]), default=None)
            if best and (norm_text(best["title"]) == norm_text(title) or title_similarity(title, best["title"]) >= 0.75):
                return ats, slug, best["id"], best["url"]
            return None
        return self._match(ats, slug, title)

    def _match(self, ats: str, slug: str, title: str) -> Optional[tuple[str, str, str, str]]:
        best, best_s = None, 0.0
        for j in self.board_jobs(ats, slug):
            s = title_similarity(title, j["title"])
            if norm_text(title) == norm_text(j["title"]):
                s = 1.0
            if s > best_s:
                best, best_s = j, s
        if best and best_s >= 0.75:
            return ats, slug, best["id"], best["url"]
        return None

    # -------------------------------------------------- public
    def resolve(self, company: str, title: str, links: list[str] | None = None) -> Optional[tuple[str, str, str, str]]:
        """Return (ats, slug, job_id, apply_url) or None."""
        for u in links or []:
            p = parse_ats_url(u)
            if p and p[1] and p[2]:
                if p[0] == "workday":  # learn the employer's Workday site from any posting link
                    self.store.add_company("workday", p[1], company, note="auto-discovered from a posting link")
                return p[0], p[1], p[2], u
        # employer-hosted page: look for an embedded / redirected ATS link
        for u in (links or [])[:2]:
            if not u or any(d in u for d in ("linkedin.", "indeed.", "glassdoor.", "ziprecruiter.")):
                continue
            try:
                r = self.http.request("GET", u, retries=1)
                for cand in [str(r.url)] + find_ats_urls(r.text[:400000]):
                    p = parse_ats_url(cand)
                    if p and p[1]:
                        if p[2]:
                            return p[0], p[1], p[2], cand
                        m = self._match(p[0], p[1], title)
                        if m:
                            return m
            except Exception as e:
                log.debug("employer page %s: %s", u, e)

        reg = self.store.companies()
        cname = norm_text(company)
        for ats in ("greenhouse", "lever", "ashby"):
            for c in reg.get(ats, []) or []:
                if norm_text(c.get("name", "")) == cname or c.get("slug", "").lower() in slug_candidates(company)[:2]:
                    m = self._match(ats, c["slug"], title)
                    if m:
                        return m

        if not self.probe_unknown or not cname:
            return None
        if self._negative.get(cname, 0) > time.time() - 86400:
            return None
        for slug in slug_candidates(company):
            for ats in ("greenhouse", "ashby", "lever"):
                jobs = self.board_jobs(ats, slug)
                if not jobs:
                    continue
                m = self._match(ats, slug, title)
                if m:  # only register boards that actually carried this posting
                    self.store.add_company(ats, slug, company, note="auto-discovered by resolver")
                    return m
        self._negative[cname] = time.time()
        return None
