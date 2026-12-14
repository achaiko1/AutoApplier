"""Send a queued application through another of the employer's own application forms.

Some employers list the same role on more than one form: an older Greenhouse board next to a new Ashby one,
a Workday career site, or a second listing that a job board links to. When a job sits on a site that often
stops applications at a bot check (Ashby, Lever), this finds the same posting on a site that rarely does and
moves the application there. Nothing about the check itself is touched: the job simply goes to the
employer's other real form, and a job with no other form stays where it is.

Where it looks, cheapest first:
1. rows already in the database for the same role (the second copy was filed as a duplicate of the first),
2. every application link a job board listed for it,
3. the employer's other boards in the registry (matched by company name),
4. a Greenhouse board guessed from the company name (checked against the public board API).
"""
from __future__ import annotations

import json
import logging
import time
from datetime import timedelta
from typing import Optional

from .db import iso
from .models import norm_text, role_key, utcnow
from .resolver import Resolver, slug_candidates
from .sources.base import parse_ats_url

log = logging.getLogger("job_agent.reroute")

# The order to try other forms in when nothing has been measured yet: the sites that showed no bot checks first.
DEFAULT_PREFERENCE = ("greenhouse", "workday", "lever", "ashby")
RECHECK_HOURS = 24  # a job with no other form found is looked at again after this long


def _company_key(name: str) -> str:
    from .models import _CORP
    return _CORP.sub("", norm_text(name or "")).replace(" ", "")


class Rerouter:
    def __init__(self, db, store, resolver: Resolver, submittable: set[str]):
        self.db = db
        self.store = store
        self.resolver = resolver
        self.submittable = set(submittable)

    # ------------------------------------------------------------------ where the same role is posted
    def _db_twins(self, job) -> list[tuple[str, str, str, str]]:
        want = role_key(job["company"], job["title"])
        out = []
        rows = self.db.q("SELECT id, company, title, ats, ats_company, ats_job_id, apply_url, url, status FROM jobs "
                         "WHERE id<>? AND ats IS NOT NULL AND ats<>? AND ats_company IS NOT NULL AND "
                         "(duplicate_of=? OR lower(trim(company))=lower(trim(?)))",
                         (job["id"], job["ats"] or "", job["id"], job["company"]))
        for r in rows:
            if r["status"] in ("SUBMITTED_CONFIRMED", "SUBMISSION_UNCERTAIN"):
                continue  # the role was already sent through that form
            if role_key(r["company"], r["title"]) == want and r["ats_job_id"]:
                out.append((r["ats"], r["ats_company"], r["ats_job_id"], r["apply_url"] or r["url"]))
        return out

    def _listed_links(self, job) -> list[tuple[str, str, str, str]]:
        try:
            extra = json.loads(job["extra"] or "{}")
        except (TypeError, ValueError):
            extra = {}
        links = [o.get("link", "") for o in extra.get("apply_options", []) or [] if isinstance(o, dict)]
        links += [job["url"] or ""]
        out = []
        for u in links:
            p = parse_ats_url(u)
            if p and p[1] and p[2] and p[0] != job["ats"]:
                out.append((p[0], p[1], p[2], u))
        return out

    def _registry(self, job, order: list[str]) -> list[tuple[str, str, str, str]]:
        ck = _company_key(job["company"])
        if not ck:
            return []
        reg = self.store.companies()
        out = []
        for ats in order:
            if ats == job["ats"]:
                continue
            for b in reg.get(ats, []) or []:
                if not b.get("enabled", True):
                    continue
                slug = str(b.get("slug", ""))
                # by the employer's name only: a board that merely shares a slug can belong to another company
                if _company_key(b.get("name", "")) == ck:
                    hit = self.resolver.find_title(ats, slug, job["title"])
                    if hit:
                        out.append(hit)
        return out

    def _guessed_greenhouse(self, job) -> list[tuple[str, str, str, str]]:
        if job["ats"] == "greenhouse":
            return []
        for slug in slug_candidates(job["company"])[:2]:
            hit = self.resolver.find_title("greenhouse", slug, job["title"])
            if hit and self._greenhouse_board_is(slug, job["company"]):
                try:
                    self.store.add_company("greenhouse", slug, job["company"], note="found while looking for another form")
                except Exception:
                    pass
                return [hit]
        return []

    def _greenhouse_board_is(self, slug: str, company: str) -> bool:
        """A guessed board must carry the employer's own name (the slug "ramp" can be another company's board)."""
        try:
            name = (self.resolver.http.get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}") or {}).get("name", "")
        except Exception:
            return False
        a, b = _company_key(name), _company_key(company)
        return bool(a) and a == b

    def alternatives(self, job, order: list[str]) -> list[tuple[str, str, str, str]]:
        """Other employer forms for this job, best site first (only sites the agent can submit on)."""
        rank = {a: i for i, a in enumerate(order)}
        here = rank.get(job["ats"] or "", len(order))
        seen, out = set(), []
        steps = (self._db_twins, self._listed_links, lambda j: self._registry(j, order), self._guessed_greenhouse)
        for step in steps:
            try:
                found = step(job)
            except Exception as e:
                log.debug("reroute step failed for job %s: %s", job["id"], e)
                found = []
            for alt in found:
                key = (alt[0], alt[1].lower(), str(alt[2]))
                if alt[0] in self.submittable and rank.get(alt[0], len(order)) < here and key not in seen:
                    seen.add(key)
                    out.append(alt)
            if out:
                break  # the cheapest place that had one is enough
        return sorted(out, key=lambda a: rank.get(a[0], len(order)))

    # ------------------------------------------------------------------ move the job
    def move(self, job, alt: tuple[str, str, str, str], why: str) -> bool:
        ats, slug, jid, url = alt
        key = f"ats:{ats}:{slug.lower()}:{jid}"
        other = self.db.one("SELECT job_id FROM dedupe_keys WHERE key=?", (key,))
        if other and other[0] != job["id"]:
            o = self.db.job(other[0])
            if o is not None and o["status"] in ("SUBMITTED_CONFIRMED", "SUBMISSION_UNCERTAIN"):
                return False  # already sent through that form
        try:
            extra = json.loads(job["extra"] or "{}")
        except (TypeError, ValueError):
            extra = {}
        extra.setdefault("routes_tried", []).append({"ats": job["ats"], "slug": job["ats_company"],
                                                     "id": job["ats_job_id"], "url": job["apply_url"]})
        extra["rerouted"] = {"to": ats, "at": iso(utcnow()), "why": why}
        if ats == "greenhouse":
            url = f"https://job-boards.greenhouse.io/embed/job_app?for={slug}&token={jid}"
        self.db.x("INSERT OR REPLACE INTO dedupe_keys(key, job_id) VALUES(?,?)", (key, job["id"]))
        if other and other[0] != job["id"]:  # the other copy now points here, so it is never sent twice
            self.db.x("UPDATE jobs SET status='DUPLICATE', duplicate_of=? WHERE id=? AND status NOT IN "
                      "('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN')", (job["id"], other[0]))
        # tries on the old form say nothing about the new one (the attempts themselves keep their own site)
        self.db.update_job(job["id"], ats=ats, ats_company=slug, ats_job_id=str(jid), apply_url=url, attempts=0,
                           extra=json.dumps(extra, default=str))
        self.db.log("reroute", f"{job['company']} | {job['title']}: moved from {job['ats']} to {ats} ({why})",
                    job_id=job["id"])
        return True

    def try_job(self, job, order: list[str], why: str) -> Optional[str]:
        """Move one job to a cleaner form if the employer has one. Returns the new site or None."""
        alts = self.alternatives(job, order)
        for alt in alts:
            if self.move(job, alt, why):
                return alt[0]
        return None

    def sweep(self, avoid: set[str], order: list[str], limit: int = 60, budget_s: float = 120.0) -> dict:
        """Look for other forms for queued jobs on the sites in `avoid`, and for jobs a bot check already
        stopped there. Each job is looked at again at most once a day."""
        if not avoid:
            return {"checked": 0, "moved": 0}
        marks = ",".join("?" * len(avoid))
        cutoff = iso(utcnow() - timedelta(hours=RECHECK_HOURS))
        rows = self.db.q(
            f"SELECT * FROM jobs WHERE duplicate_of IS NULL AND ats IN ({marks}) AND (status='QUALIFIED' OR "
            "(status='SKIPPED' AND blocker LIKE 'Not sent: % CAPTCHA%')) AND "
            "(json_extract(extra,'$.reroute_checked') IS NULL OR json_extract(extra,'$.reroute_checked') < ?) "
            "ORDER BY CASE status WHEN 'SKIPPED' THEN 0 ELSE 1 END, COALESCE(match_score,0) DESC, score DESC LIMIT ?",
            (*sorted(avoid), cutoff, limit))
        start, checked, moved, by = time.time(), 0, 0, {}
        for r in rows:
            if time.time() - start > budget_s:
                break
            checked += 1
            to = self.try_job(r, order, f"{r['ats']} often shows bot checks")
            if to:
                moved += 1
                by[to] = by.get(to, 0) + 1
                if r["status"] == "SKIPPED":
                    self.db.update_job(r["id"], status="QUALIFIED", blocker=None, not_before=None)
            else:
                cur = self.db.job(r["id"])
                try:
                    extra = json.loads(cur["extra"] or "{}")
                except (TypeError, ValueError):
                    extra = {}
                extra["reroute_checked"] = iso(utcnow())
                self.db.update_job(r["id"], extra=json.dumps(extra, default=str))
        if moved:
            self.db.log("reroute", f"{moved} of {checked} jobs moved to another of the employer's forms: "
                        + ", ".join(f"{n} to {a}" for a, n in sorted(by.items())))
        return {"checked": checked, "moved": moved, **({"to": by} if by else {})}


def clean_send_rates(db, days: float = 3) -> dict[str, dict]:
    """Per site, measured over the last `days` of live tries: how many tries, how many went through, how many
    hit a bot check, and the smoothed share that went through cleanly (a prior of 1 in 2)."""
    out: dict[str, dict] = {}
    for r in db.q("SELECT COALESCE(j.ats,'') ats, count(*) n, "
                  "sum(CASE WHEN a.status IN ('SUBMITTED_CONFIRMED','SUBMISSION_UNCERTAIN') THEN 1 ELSE 0 END) sent, "
                  "sum(CASE WHEN a.status='BLOCKED' AND (lower(a.reason) LIKE '%captcha%' OR lower(a.reason) LIKE "
                  "'%bot check%') THEN 1 ELSE 0 END) b FROM attempts a JOIN jobs j ON j.id=a.job_id "
                  "WHERE a.mode='live' AND a.finished_at IS NOT NULL AND a.started_at>=? GROUP BY 1",
                  (iso(utcnow() - timedelta(days=days)),)):
        if not r["ats"]:
            continue
        n, sent, b = r["n"] or 0, r["sent"] or 0, r["b"] or 0
        out[r["ats"]] = {"tries": n, "sent": sent, "captcha": b, "p": (sent + 1) / (n + 2),
                         "captcha_rate": b / n if n else 0.0}
    return out


def preference(rates: dict[str, dict], submittable: set[str]) -> list[str]:
    """Sites, best chance of a clean send first. Measured rates win once a site has 5+ tries; until then a
    site keeps its place in DEFAULT_PREFERENCE."""
    base = {a: i for i, a in enumerate(DEFAULT_PREFERENCE)}
    prior = {a: 0.9 - 0.15 * i for a, i in base.items()}

    def p(a: str) -> float:
        r = rates.get(a)
        if r and r["tries"] >= 5:
            return r["p"] * (1 - r["captcha_rate"])
        return prior.get(a, 0.4)
    return sorted(submittable, key=lambda a: (-p(a), base.get(a, 99)))


def walled(rates: dict[str, dict], threshold: float = 0.25) -> set[str]:
    """Sites worth looking past: a bot check on `threshold`+ of recent tries, or Ashby / Lever before
    there is enough data (they showed 45-89% bot checks when last measured)."""
    out = set()
    for a in ("ashby", "lever"):
        r = rates.get(a)
        if not r or r["tries"] < 5 or r["captcha_rate"] >= threshold:
            out.add(a)
    for a, r in rates.items():
        if r["tries"] >= 5 and r["captcha_rate"] >= threshold:
            out.add(a)
    return out
